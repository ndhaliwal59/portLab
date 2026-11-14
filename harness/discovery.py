"""Deterministic discovery-v3 packet formation and ranking.

This module deliberately consumes already-collected evidence. It never runs a
workload or shell command, so planning is safe to repeat and easy to test.
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
from collections import defaultdict
from pathlib import Path

SCHEMA = "discovery-v3"
POLICY_FINGERPRINT = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
CORRELATION_THRESHOLD = 0.90
MIN_CORRELATION_WORKLOADS = 3
SPEEDUPS = {"numeric-loop": 10.0, "string-dict": 3.0, "object-heavy": 1.25}
HAZARDS = {"callback", "dynamic-attribute", "eval", "global-mutation", "generator",
           "async", "control-exception", "subclass-override"}


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _digest(value):
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _cosine(left, right):
    keys = sorted(set(left) | set(right))
    dot = sum(left.get(key, 0.0) * right.get(key, 0.0) for key in keys)
    a = math.sqrt(sum(left.get(key, 0.0) ** 2 for key in keys))
    b = math.sqrt(sum(right.get(key, 0.0) ** 2 for key in keys))
    return dot / (a * b) if a and b else 0.0


def complete_link_clusters(vectors, threshold=CORRELATION_THRESHOLD):
    """Stable complete-link agglomeration over workload-share vectors."""
    clusters = [{key} for key in sorted(vectors)]
    while True:
        choices = []
        for i, left in enumerate(clusters):
            for j in range(i + 1, len(clusters)):
                right = clusters[j]
                score = min(_cosine(vectors[a], vectors[b]) for a in sorted(left)
                            for b in sorted(right))
                if score >= threshold:
                    choices.append((-score, tuple(sorted(left)), tuple(sorted(right)), i, j))
        if not choices:
            break
        _, _, _, i, j = min(choices)
        merged = clusters[i] | clusters[j]
        clusters = [c for n, c in enumerate(clusters) if n not in {i, j}] + [merged]
        clusters.sort(key=lambda c: tuple(sorted(c)))
    return [sorted(c) for c in clusters]


def inspect_source(path, qualname=None):
    """Return bounded, deterministic shape and hazard evidence for a source file."""
    try:
        source = Path(path).read_bytes()
        tree = ast.parse(source)
    except (OSError, SyntaxError, UnicodeError):
        return {"shape": "unclassified", "hazards": ["unresolved-source"]}
    target = tree
    if qualname:
        wanted = [part for part in qualname.split(".") if part != "<locals>"]
        matches = []

        def find(nodes, prefix=()):
            for child in nodes:
                if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    names = (*prefix, child.name)
                    if list(names) == wanted:
                        matches.append(child)
                    find(child.body, names)
        find(tree.body)
        if not matches:
            return {"shape": "unclassified", "hazards": ["unresolved-source"]}
        target = min(matches, key=lambda node: node.lineno)
    nodes = list(ast.walk(target))
    names = {node.id for node in nodes if isinstance(node, ast.Name)}
    parameters = {arg.arg for node in nodes if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                  for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)}
    attributes = {node.attr for node in nodes if isinstance(node, ast.Attribute)}
    hazards = set()
    if qualname and "." in qualname:
        wanted_owner = qualname.split(".")[:-1]
        def has_derived_class(nodes, prefix=()):
            for child in nodes:
                if isinstance(child, ast.ClassDef):
                    names_path = (*prefix, child.name)
                    if list(names_path) == wanted_owner and child.bases:
                        return True
                    if has_derived_class(child.body, names_path):
                        return True
            return False
        if has_derived_class(tree.body):
            hazards.add("subclass-override")
    for node in nodes:
        if isinstance(node, (ast.Yield, ast.YieldFrom)):
            hazards.add("generator")
        if isinstance(node, (ast.AsyncFunctionDef, ast.Await)):
            hazards.add("async")
        if isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id in parameters:
                hazards.add("callback")
            if isinstance(fn, ast.Name) and fn.id in {"eval", "exec"}:
                hazards.add("eval")
            if isinstance(fn, ast.Name) and fn.id in {"getattr", "setattr", "delattr"}:
                hazards.add("dynamic-attribute")
            if isinstance(fn, ast.Attribute) and fn.attr in {"setattr", "__getattribute__", "__getattr__"}:
                hazards.add("dynamic-attribute")
            if ((isinstance(fn, ast.Name) and fn.id in {"map", "filter", "sorted"}) or
                    (isinstance(fn, ast.Attribute) and fn.attr in {"map", "filter", "sorted"})):
                if node.args and isinstance(node.args[0], (ast.Lambda, ast.Name)):
                    hazards.add("callback")
        if isinstance(node, ast.Global):
            hazards.add("global-mutation")
        if isinstance(node, ast.Raise):
            hazards.add("control-exception")
        if isinstance(node, ast.ClassDef) and node.bases:
            if any(isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) for child in node.body):
                hazards.add("subclass-override")
    loop_count = sum(isinstance(node, (ast.For, ast.While, ast.comprehension)) for node in nodes)
    numeric = bool(names & {"range", "sum", "min", "max", "int", "float"})
    stringy = bool(names & {"str", "dict"} or attributes & {
        "split", "join", "replace", "strip", "lstrip", "rstrip", "startswith", "endswith",
        "get", "items", "keys", "values", "setdefault"})
    if loop_count and numeric:
        shape = "numeric-loop"
    elif stringy:
        shape = "string-dict"
    elif loop_count:
        shape = "object-heavy"
    else:
        shape = "unclassified"
    return {"shape": shape, "hazards": sorted(hazards),
            "line": getattr(target, "lineno", 1),
            "end_line": getattr(target, "end_lineno", max(
                (getattr(node, "end_lineno", 0) or 0 for node in nodes), default=1)),
            "source_sha256": hashlib.sha256(source).hexdigest()}


def _member_id(row):
    return row.get("id") or f"{row.get('file')}::{row.get('qualname')}:{row.get('line', 0)}"


def _member_python_samples(row, repetitions):
    source_path = Path(row.get("file", ""))
    source_line = int(row.get("line", 0) or 0)
    end_line = int(row.get("end_line", source_line) or 0)
    member_name = row.get("qualname", "").split(".")[-1]
    total = 0
    for repetition in repetitions:
        for identity, count in (repetition.get("python_function_samples") or {}).items():
            path, separator, function_line = identity.partition("::")
            function, line_separator, line = function_line.rpartition(":")
            if path != source_path.as_posix() or not line_separator or not line.isdigit():
                continue
            if function.split(".")[-1] != member_name:
                continue
            sampled_line = int(line)
            if source_line <= sampled_line <= end_line:
                total += int(count)
    return total


def add_sampled_inventory(spec, inventory, workload_evidence, reference_root):
    """Add source-resolved py-spy members missing from the cProfile inventory."""
    from .source_identity import identity_id, load_index, match_frame
    rows = list(inventory.get("opportunities", []))
    known = {(row.get("file"), row.get("qualname"), row.get("line")) for row in rows}
    indexes = {}
    for evidence in workload_evidence.get("results", []):
        if evidence.get("role") != "primary":
            continue
        py_spy = ((evidence.get("discovery_profile") or {}).get("py_spy") or {})
        counts = {}
        for repetition in py_spy.get("repetitions", []):
            for frame, count in (repetition.get("python_function_samples") or {}).items():
                counts[frame] = counts.get(frame, 0) + int(count)
        for frame, count in sorted(counts.items()):
            if count <= 0:
                continue
            relative, separator, tail = frame.partition("::")
            function, line_separator, line = tail.rpartition(":")
            if not separator or not line_separator or not line.isdigit():
                continue
            index = load_index(indexes, spec, reference_root, relative)
            match = match_frame(index, function, int(line), path=relative)
            identity = match.identity
            if identity is None:
                continue
            key = (relative, identity.qualname, identity.lineno)
            if key in known:
                continue
            known.add(key)
            row = {"id": identity_id(identity), "file": relative,
                "function": identity.name, "qualname": identity.qualname,
                "line": identity.lineno, "tests": sorted(getattr(spec, "tests", []) or []),
                "workloads": [], "source": "py-spy-sample", "primary_share": 0.0,
                "suitability": [], "restrictions": [], "sampled_only": True}
            rows.append(row)
    rows.sort(key=lambda row: (row.get("file", ""), row.get("qualname", ""),
                               row.get("line", 0), row.get("id", "")))
    inventory["opportunities"] = rows
    return inventory


def _workload_vectors(members, normalized_vectors=None):
    if normalized_vectors is not None:
        return {_member_id(row): normalized_vectors.get(_member_id(row), {}) for row in members}
    normalizers = {}
    vectors = {}
    for row in members:
        vector = {}
        for item in row.get("workloads", []):
            wid = item.get("id")
            seconds = item.get("exclusive_seconds")
            if isinstance(wid, str) and isinstance(seconds, (int, float)) and seconds > 0:
                total = float(normalizers.get(wid, 1.0) or 1.0)
                vector[wid] = float(seconds) / total
        vectors[_member_id(row)] = vector
    return vectors


def _candidate_units(members, workload_count, safe_for_expansion=None, observed_edges=(),
                     normalized_vectors=None):
    by_file, by_class = defaultdict(list), defaultdict(list)
    for row in members:
        by_file[row["file"]].append(row)
        qual = row.get("qualname", "")
        owner = qual.rsplit(".", 1)[0] if "." in qual else ""
        if owner:
            by_class[(row["file"], owner)].append(row)
    units = []
    # Standalone functions are retained as the residual unit for each function.
    for row in members:
        units.append(("function", [row], "standalone"))
    for (file, owner), rows in sorted(by_class.items()):
        if len(rows) > 1:
            units.append(("class", rows, owner))
    for file, rows in sorted(by_file.items()):
        if len(rows) > 1:
            units.append(("module", rows, file))
    by_source_key = {f"{row.get('file')}::{row.get('qualname')}:{row.get('line', 0)}": row
                     for row in members}
    descendants = defaultdict(set)
    for edge in observed_edges:
        caller, callee = edge.get("caller"), edge.get("callee")
        if caller in by_source_key and callee in by_source_key:
            if (safe_for_expansion is None or
                    (_member_id(by_source_key[caller]) in safe_for_expansion and
                     _member_id(by_source_key[callee]) in safe_for_expansion)):
                descendants[caller].add(callee)
    for root in sorted(descendants):
        seen, pending = {root}, [root]
        while pending:
            current = pending.pop()
            for child in sorted(descendants.get(current, ())):
                if child not in seen:
                    seen.add(child)
                    pending.append(child)
        if len(seen) > 1:
            units.append(("subtree", [by_source_key[key] for key in sorted(seen)], root))
    if workload_count >= MIN_CORRELATION_WORKLOADS:
        expandable = [row for row in members if safe_for_expansion is None or
                      _member_id(row) in safe_for_expansion]
        vectors = _workload_vectors(expandable, normalized_vectors)
        for cluster in complete_link_clusters(vectors):
            if len(cluster) > 1:
                by_id = {_member_id(row): row for row in members}
                rows = [by_id[key] for key in cluster]
                units.append(("subtree", rows, "correlated"))
    unique = {}
    for kind, rows, label in units:
        ids = sorted({_member_id(row) for row in rows})
        key = (kind, tuple(ids))
        unique[key] = (kind, [next(row for row in members if _member_id(row) == ident)
                              for ident in ids], label)
    return list(unique.values())


def build_plan(spec, profile, workload_evidence, *, calibration, dependency_fingerprint,
               code_fingerprint=None, cached_receipts=()):
    """Produce ranked, positive-gain packets from source-resolved profile rows.

    ``profile['opportunities']`` is the shared source-resolved function inventory.
    """
    if not isinstance(calibration, dict) or not calibration.get("complete"):
        return _blocked("crossing-calibration-incomplete", "bench-box crossing calibration is incomplete")
    if workload_evidence.get("complete") is not True:
        return _blocked("workload-evidence-incomplete", "workload timing or attribution evidence is incomplete")
    if any(not isinstance((row.get("discovery_profile") or {}).get("edges"), list)
           for row in workload_evidence.get("results", [])):
        return _blocked("call-graph-evidence-incomplete", "sampled call edges are incomplete")
    members = []
    for row in profile.get("opportunities", []):
        if not row.get("file") or not row.get("qualname"):
            continue
        members.append(row)
    members.sort(key=lambda row: (_member_id(row), row.get("file", ""), row.get("line", 0)))
    if not members:
        return {"schema": SCHEMA, "decision_state": "no-positive-net-gain", "packets": [],
                "opportunities": profile.get("opportunities", []), "blocker": None,
                "stop_reason": "no source-resolved profiled functions have positive net gain"}
    primary_ids = sorted(item["id"] for item in workload_evidence.get("workloads", [])
                         if item.get("role") == "primary")
    costs = calibration.get("costs") or {}
    ffi = float(costs.get("ffi_seconds", -1))
    conversion = costs.get("conversion_seconds") or {}
    if ffi < 0:
        return _blocked("crossing-calibration-incomplete", "calibration is missing FFI cost")
    safe_for_expansion = set()
    evidence_by_id = {row.get("id"): row for row in workload_evidence.get("results", [])}
    observed_edges = [edge for wid in primary_ids
                      for edge in ((evidence_by_id.get(wid) or {}).get("discovery_profile") or {}).get("edges", [])]
    independent_count = len({(evidence_by_id.get(wid) or {}).get("source") or wid
                              for wid in primary_ids})
    normalized_vectors = {}
    scoring_rows_by_id = {}
    source_evidence, source_records = {}, {}
    for row in members:
        source_path = Path(spec.root) / spec.reference / row["file"]
        shape_data = inspect_source(source_path, row["qualname"])
        if "unresolved-source" in shape_data["hazards"]:
            return _blocked("source-evidence-incomplete", "a profiled function could not be resolved in pinned source")
        source_evidence[_member_id(row)] = shape_data
        row.update(suitability=[shape_data["shape"]], hazards=shape_data["hazards"],
                   restrictions=shape_data["hazards"])
        if not shape_data["hazards"]:
            safe_for_expansion.add(_member_id(row))
        source_span = {key: shape_data[key] for key in ("line", "end_line", "source_sha256")}
        source_records[_member_id(row)] = {"file": row["file"], "qualname": row["qualname"],
            **source_span, "relevant_tests": row.get("tests", [])}
        scoring_row = {**row, **source_span}
        scoring_rows_by_id[_member_id(row)] = scoring_row
        vector = {}
        for wid in primary_ids:
            profile_row = evidence_by_id.get(wid) or {}
            py_spy = ((profile_row.get("discovery_profile") or {}).get("py_spy") or {})
            repetitions = py_spy.get("repetitions", [])
            total = sum(int(sample.get("sample_count", 0)) for sample in repetitions)
            contribution = _member_python_samples(scoring_row, repetitions)
            if total > 0 and contribution > 0:
                vector[wid] = contribution / total
        normalized_vectors[_member_id(row)] = vector
    units = _candidate_units(members, independent_count, safe_for_expansion,
                             observed_edges, normalized_vectors)
    packets = []
    for kind, rows, label in units:
        ids = sorted({_member_id(row) for row in rows})
        boundary_calls = 0
        weighted_wall = 0.0
        workload_gains = []
        assumptions = []
        hazards = set()
        shapes = set()
        spans = []
        scoring_rows = []
        for row in rows:
            shape_data = source_evidence[_member_id(row)]
            shapes.add(shape_data["shape"])
            hazards.update(shape_data["hazards"])
            scoring_rows.append(scoring_rows_by_id[_member_id(row)])
            spans.append(source_records[_member_id(row)])
        shape = next(iter(shapes)) if len(shapes) == 1 else "unclassified"
        speedup = SPEEDUPS.get(shape, 1.0)
        sampled_arguments, sampled_returns = {}, {}
        for wid in primary_ids:
            observed = (evidence_by_id.get(wid) or {}).get("discovery_profile") or {}
            for identity, value in (observed.get("arguments") or {}).items():
                if any(identity.startswith(f"{row['file']}::{row['qualname']}:") for row in rows):
                    sampled_arguments[f"{wid}:{identity}"] = value
            for identity, value in (observed.get("returns") or {}).items():
                if any(identity.startswith(f"{row['file']}::{row['qualname']}:") for row in rows):
                    sampled_returns[f"{wid}:{identity}"] = value
        for wid in primary_ids:
            evidence_row = evidence_by_id.get(wid) or {}
            py_spy = ((evidence_row.get("discovery_profile") or {}).get("py_spy") or {})
            repetitions = py_spy.get("repetitions", [])
            sample_total = sum(int(sample.get("sample_count", 0)) for sample in repetitions)
            function_samples = sum(_member_python_samples(row, repetitions) for row in scoring_rows)
            weight = next((float(item.get("weight", 1)) for item in workload_evidence.get("workloads", [])
                           if item.get("id") == wid), 1.0)
            samples = (evidence_by_id.get(wid) or {}).get("samples_ns") or []
            wall = sorted(int(value) for value in samples)[len(samples) // 2] / 1e9 if samples else 0.0
            seconds = wall * function_samples / sample_total if sample_total > 0 else 0.0
            weighted_wall += wall * weight
            member_keys = {f"{row.get('file')}::{row.get('qualname')}:{row.get('line', 0)}"
                           for row in rows}
            edges = ((evidence_by_id.get(wid) or {}).get("discovery_profile") or {}).get("edges", [])
            crossing = 0
            for edge in edges:
                caller_inside = edge.get("caller") in member_keys
                callee_inside = edge.get("callee") in member_keys
                if caller_inside != callee_inside:
                    crossing += int(edge.get("calls", 0) or 0)
            boundary_calls += crossing
            shape_costs = []
            observed = (evidence_by_id.get(wid) or {}).get("discovery_profile") or {}
            for identity, arguments in (observed.get("arguments") or {}).items():
                if not any(identity.startswith(f"{row['file']}::{row['qualname']}:") for row in rows):
                    continue
                for value in arguments.values():
                    type_name = value.get("type") if isinstance(value, dict) else None
                    key = type_name
                    if type_name in {"builtins.list", "builtins.tuple"} and set(value.get("items", [])) <= {"builtins.int"}:
                        key = "builtins.list_int_128"
                    if key in conversion:
                        shape_costs.append(float(conversion[key]))
                    elif key not in {"builtins.NoneType", "builtins.bool", "builtins.int", "builtins.float"}:
                        # The writer can preserve opaque values as PyObject;
                        # no extraction is assumed unless a typed converter is measured.
                        assumptions.append(f"{key or 'unknown'} passed as opaque PyObject")
            conversion_cost = sum(shape_costs)
            saved = seconds * (1 - 1 / speedup) if speedup > 1 else 0.0
            cost = crossing * (ffi + conversion_cost)
            py_spy = ((evidence_by_id.get(wid) or {}).get("discovery_profile") or {}).get("py_spy") or {}
            samples = py_spy.get("repetitions", [])
            python_samples = sum(int(sample.get("python_samples", 0)) for sample in samples)
            native_samples = sum(int(sample.get("native_samples", 0)) for sample in samples)
            workload_gains.append({"workload_id": wid, "weight": weight,
                "interpreted_seconds": round(seconds, 9), "estimated_saved_seconds": round(saved, 9),
                "crossing_calls": crossing, "crossing_cost_seconds": round(cost, 9),
                "wall_median_seconds": round(wall, 9),
                "py_spy_python_samples": python_samples, "py_spy_native_samples": native_samples,
                "native_time_excluded": True,
                "net_gain_seconds": round(weight * (saved - cost), 9)})
        gain = round(sum(item["net_gain_seconds"] for item in workload_gains), 9)
        if shape == "unclassified":
            assumptions.append("unclassified source receives no acceleration credit")
            gain = min(gain, 0.0)
        else:
            assumptions.append(f"{shape} estimated at {speedup:g}x speedup")
        packet = {"unit_kind": kind, "label": label, "members": spans,
            "member_ids": ids, "source_fingerprint": _digest(spans),
            "code_fingerprint": code_fingerprint or _digest(spans),
            "dependency_fingerprint": dependency_fingerprint,
            "workload_fingerprint": workload_evidence.get("fingerprint"),
            "environment_fingerprint": workload_evidence.get("environment_fingerprint"),
            "policy_fingerprint": workload_evidence.get("policy_fingerprint"),
            "workload_evidence": workload_gains, "crossing_calls": boundary_calls,
            "sampled_argument_shapes": sampled_arguments,
            "sampled_return_shapes": sampled_returns,
            "conversion_costs": conversion, "gain_estimate_seconds": gain,
            "relative_gain": round(gain / weighted_wall, 9) if weighted_wall > 0 else 0.0,
            "assumptions": assumptions, "hazards": sorted(hazards),
            "restrictions": sorted(hazards), "relevant_tests": sorted({test for row in rows
                for test in row.get("tests", [])}), "prerequisites": [],
            "conflict_groups": sorted({f"file:{row['file']}" for row in rows} |
                {f"type:{row['file']}::{row['qualname'].rsplit('.', 1)[0]}"
                 for row in rows if "." in row.get("qualname", "")}),
            "task_effort": {"estimate": "review packet members and Rust boundary", "selection_input": False}}
        packet["id"] = "packet-" + _digest({k: packet[k] for k in
            ("unit_kind", "member_ids", "source_fingerprint", "dependency_fingerprint",
             "workload_fingerprint", "environment_fingerprint", "policy_fingerprint")})[:20]
        packets.append(packet)
    packets.sort(key=lambda packet: (-packet["relative_gain"],
                                     -packet["gain_estimate_seconds"], packet["id"]))
    selected, claimed = [], set()
    for rank, packet in enumerate(packets, 1):
        packet["rank"] = rank
        members_for_packet = set(packet["member_ids"])
        if packet["gain_estimate_seconds"] > 0 and not members_for_packet & claimed:
            packet["selection"] = "selected"
            packet["selection_order"] = len(selected) + 1
            claimed |= members_for_packet
            selected.append(packet)
        else:
            packet["selection"] = "overlap" if members_for_packet & claimed else "non-positive-gain"
    _attach_conflict_order(packets)
    eligible_count = len(selected)
    cached_count = 0
    if cached_receipts:
        valid = {receipt.get("packet_id") for receipt in cached_receipts
                 if isinstance(receipt, dict) and _receipt_matches(receipt, packets)}
        for packet in selected:
            if packet["id"] in valid:
                packet["selection"] = "cached"
                cached_count += 1
        selected = [packet for packet in selected if packet["selection"] != "cached"]
    state = "actionable" if selected else (
        "all-cached" if eligible_count > 0 and cached_count == eligible_count else "no-positive-net-gain")
    return {"schema": SCHEMA, "controller_assigned": True,
            "decision_state": state, "packets": packets,
            "opportunities": profile.get("opportunities", []),
            "stop_reason": ("all eligible packets have non-positive net gain" if state == "no-positive-net-gain"
                            else "all positive packets have exact matching outcome receipts" if state == "all-cached"
                            else None),
            "summary": "correlated, net-gain-ranked porting packets",
            "selection": {"positive_packets": len(selected), "overlap_policy": "greedy-member-disjoint"},
            "evidence_fingerprints": {key: workload_evidence.get(key) for key in
                ("fingerprint", "environment_fingerprint", "policy_fingerprint")}}


def _attach_conflict_order(packets):
    groups = defaultdict(list)
    for packet in packets:
        for group in packet["conflict_groups"]:
            groups[group].append(packet)
    for group, rows in groups.items():
        for index, packet in enumerate(sorted(rows, key=lambda p: (p["rank"], p["id"])), 1):
            packet.setdefault("conflicts", []).append({"group": group, "order": index})


def _receipt_matches(receipt, packets):
    packet = next((p for p in packets if p["id"] == receipt.get("packet_id")), None)
    return bool(packet and all(receipt.get(key) == packet.get(packet_key) for key, packet_key in (
        ("code_fingerprint", "code_fingerprint"), ("dependency_fingerprint", "dependency_fingerprint"),
        ("workload_fingerprint", "workload_fingerprint"), ("environment_fingerprint", "environment_fingerprint"),
        ("policy_fingerprint", "policy_fingerprint"))) and receipt.get("outcome") in {"accepted", "rejected"})


def _blocked(code, reason):
    blocker = {"stage": "discovery", "code": code, "reason": reason,
               "remedy": "complete the required discovery measurements before ranking tasks"}
    return {"schema": SCHEMA, "decision_state": "blocked", "packets": [], "opportunities": [],
            "blocker": blocker}
