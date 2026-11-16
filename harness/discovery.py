"""Deterministic discovery-v3 packet formation and ranking.

This module deliberately consumes already-collected evidence. It never runs a
workload or shell command, so planning is safe to repeat and easy to test.
"""
from __future__ import annotations

import ast
import hashlib
import heapq
import json
import math
import os
import subprocess
import sys
import tempfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SCHEMA = "discovery-v4"
DISCOVERY_EVIDENCE_VERSION = "python-leaf-attribution-v3"
POLICY_FINGERPRINT = hashlib.sha256(Path(__file__).read_bytes() +
    Path(__file__).with_name("discovery_worker.py").read_bytes()).hexdigest()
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
    clusters = {(key,) for key in vectors}
    neighbors = {cluster: {} for cluster in clusters}
    choices = []
    ordered = sorted(clusters)
    for i, left in enumerate(ordered):
        for right in ordered[i + 1:]:
            score = _cosine(vectors[left[0]], vectors[right[0]])
            if score >= threshold:
                neighbors[left][right] = neighbors[right][left] = score
                choices.append((-score, left, right))
    heapq.heapify(choices)
    while choices:
        _, left, right = heapq.heappop(choices)
        if left not in clusters or right not in clusters:
            continue
        merged = tuple(sorted((*left, *right)))
        # Complete-link similarity is the minimum of the two old similarities.
        # A pair below threshold can never qualify after a merge.
        common = neighbors[left].keys() & neighbors[right].keys()
        merged_neighbors = {other: min(neighbors[left][other], neighbors[right][other])
                            for other in common}
        for old in (left, right):
            for other in neighbors[old]:
                neighbors[other].pop(old, None)
            del neighbors[old]
            clusters.remove(old)
        neighbors[merged] = merged_neighbors
        clusters.add(merged)
        for other, score in merged_neighbors.items():
            neighbors[other][merged] = score
            a, b = sorted((merged, other))
            heapq.heappush(choices, (-score, a, b))
    return [list(cluster) for cluster in sorted(clusters)]


def inspect_source(path, qualname=None, *, lineno=None, cache=None):
    """Return bounded, deterministic shape and hazard evidence for a source file."""
    try:
        path = Path(path)
        document = cache.get(path) if cache is not None else None
        if document is None:
            source = path.read_bytes()
            tree = ast.parse(source)
            targets = defaultdict(list)
            def index(nodes, prefix=()):
                for child in nodes:
                    if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                        names = (*prefix, child.name)
                        targets[names].append(child)
                        index(child.body, names)
            index(tree.body)
            document = (tree, targets, hashlib.sha256(source).hexdigest())
            if cache is not None:
                cache[path] = document
        tree, targets, source_sha256 = document
    except (OSError, SyntaxError, UnicodeError):
        return {"shape": "unclassified", "hazards": ["unresolved-source"]}
    target = tree
    if qualname:
        wanted = [part for part in qualname.split(".") if part != "<locals>"]
        matches = targets.get(tuple(wanted), [])
        # Property getters/setters (and redefinitions) share a qualified name.
        # Preserve the profiled definition instead of rewriting a setter's
        # source span to its getter while keeping the setter's canonical ID.
        if lineno is not None and len(matches) > 1:
            matches = [node for node in matches if node.lineno == lineno]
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
            "source_sha256": source_sha256}


def _member_id(row):
    return row.get("id") or f"{row.get('file')}::{row.get('qualname')}:{row.get('line', 0)}"


def _python_sample_index(repetitions, spec, reference_root, indexes):
    from .source_identity import load_index, match_frame
    samples = defaultdict(int)
    for repetition in repetitions:
        for identity, count in (repetition.get("python_function_samples") or {}).items():
            path, _, function_line = identity.partition("::")
            function, separator, line = function_line.rpartition(":")
            if separator and line.isdigit():
                index = load_index(indexes, spec, reference_root, path)
                match = match_frame(index, function, int(line), path=path)
                if match.identity is not None:
                    identity = match.identity
                    samples[(path, identity.qualname, identity.lineno)] += int(count)
    return samples


def _observation_index(observations):
    index = defaultdict(list)
    for position, (identity, value) in enumerate(observations.items()):
        source, separator, tail = identity.partition("::")
        qualname, colon, _ = tail.partition(":")
        if separator and colon:
            index[f"{source}::{qualname}"].append((position, identity, value))
    return index


def _matching_observations(index, member_names):
    # Retain evidence order, including floating-point conversion-cost summation.
    return sorted((entry for name in member_names for entry in index.get(name, ())),
                  key=lambda entry: entry[0])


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
    by_id = {}
    for row in members:
        by_id.setdefault(_member_id(row), row)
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
                rows = [by_id[key] for key in cluster]
                units.append(("subtree", rows, "correlated"))
    unique = {}
    for kind, rows, label in units:
        ids = sorted({_member_id(row) for row in rows})
        key = (kind, tuple(ids))
        unique[key] = (kind, [by_id[ident] for ident in ids], label)
    return list(unique.values())


def _score_packet(unit, context):
    kind, rows, label = unit
    source_evidence = context["source_evidence"]
    source_records = context["source_records"]
    scoring_rows_by_id = context["members"]
    primary_ids = context["primary_ids"]
    workload_stats = context["workload_stats"]
    member_samples = context["member_samples"]
    conversion, ffi = context["conversion"], context["ffi"]
    code_fingerprint = context["code_fingerprint"]
    dependency_fingerprint = context["dependency_fingerprint"]
    workload_evidence = context["workload_evidence"]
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
    member_keys = {f"{row.get('file')}::{row.get('qualname')}:{row.get('line', 0)}"
                   for row in rows}
    member_names = {f"{row['file']}::{row['qualname']}" for row in rows}
    for shape in sorted(shapes):
        if shape in SPEEDUPS:
            assumptions.append(f"{shape} estimated at {SPEEDUPS[shape]:g}x speedup")
        else:
            assumptions.append("unclassified source receives no acceleration credit")

    def value_cost(value):
        type_name = value.get("type") if isinstance(value, dict) else None
        key = type_name
        if (type_name in {"builtins.list", "builtins.tuple"} and
                value.get("items") and set(value["items"]) == {"builtins.int"}):
            key = "builtins.list_int_128"
        if key in conversion:
            return float(conversion[key])
        if key not in {"builtins.NoneType", "builtins.bool", "builtins.int", "builtins.float"}:
            assumptions.append(f"{key or 'unknown'} passed as opaque PyObject")
        return 0.0

    sampled_arguments, sampled_returns = {}, {}
    for wid in primary_ids:
        stats = workload_stats[wid]
        argument_rows = _matching_observations(stats["arguments"], member_names)
        for _, identity, value in argument_rows:
            sampled_arguments[f"{wid}:{identity}"] = value
        for _, identity, value in _matching_observations(stats["returns"], member_names):
            sampled_returns[f"{wid}:{identity}"] = value
        sample_total = stats["total"]
        weight, wall = stats["weight"], stats["wall"]
        seconds = saved = 0.0
        for row in scoring_rows:
            member_id = _member_id(row)
            member_seconds = (wall * member_samples[member_id][wid] / sample_total
                              if sample_total > 0 else 0.0)
            seconds += member_seconds
            speedup = SPEEDUPS.get(source_evidence[member_id]["shape"], 1.0)
            saved += member_seconds * (1 - 1 / speedup)
        weighted_wall += wall * weight
        crossing, cost = 0, 0.0

        def crossing_cost(identity):
            arguments = stats["argument_values"].get(identity, {})
            values = list(arguments.values())
            if identity in stats["return_values"]:
                values.append(stats["return_values"][identity])
            return ffi + sum(value_cost(value) for value in values)

        incident = {position for key in member_keys for position in stats["incident"].get(key, ())}
        for position in sorted(incident):
            edge = stats["edges"][position]
            caller_inside = edge.get("caller") in member_keys
            callee_inside = edge.get("callee") in member_keys
            if caller_inside != callee_inside:
                calls = int(edge.get("calls", 0) or 0)
                crossing += calls
                cost += calls * crossing_cost(edge.get("callee"))
        # Top-level API invocations have no recorded library caller. Charge
        # their crossings too, while internal edges in a batch stay in Rust.
        for identity in sorted(member_keys):
            calls = max(0, int(stats["calls"].get(identity, 0)) -
                        stats["incoming_calls"].get(identity, 0))
            crossing += calls
            if calls:
                cost += calls * crossing_cost(identity)
        boundary_calls += crossing
        workload_gains.append({"workload_id": wid, "weight": weight,
            "interpreted_seconds": round(seconds, 9), "estimated_saved_seconds": round(saved, 9),
            "crossing_calls": crossing, "crossing_cost_seconds": round(cost, 9),
            "wall_median_seconds": round(wall, 9),
            "py_spy_python_samples": stats["python"], "py_spy_native_samples": stats["native"],
            "native_time_excluded": True,
            "net_gain_seconds": round(weight * (saved - cost), 9)})
    gain = round(sum(item["net_gain_seconds"] for item in workload_gains), 9)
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
        "assumptions": sorted(set(assumptions)), "hazards": sorted(hazards),
        "restrictions": sorted(hazards), "relevant_tests": sorted({test for row in rows
            for test in row.get("tests", [])}), "prerequisites": [],
        "conflict_groups": sorted({f"file:{row['file']}" for row in rows} |
            {f"type:{row['file']}::{row['qualname'].rsplit('.', 1)[0]}"
             for row in rows if "." in row.get("qualname", "")}),
        "task_effort": {"estimate": "review packet members and Rust boundary", "selection_input": False}}
    packet["id"] = "packet-" + _digest({k: packet[k] for k in
        ("unit_kind", "member_ids", "source_fingerprint", "dependency_fingerprint",
         "workload_fingerprint", "environment_fingerprint", "policy_fingerprint")})[:20]
    return packet


def _ranking_worker_count(requested, units):
    try:
        cpus = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        cpus = os.cpu_count() or 1
    limit = min(3, max(1, cpus - 1), max(1, units))
    if requested is not None and (type(requested) is not int or requested < 1):
        raise ValueError("ranking_workers must be a positive integer")
    return min(requested, limit) if requested is not None else limit


def _run_ranking_batch(request):
    context, batch, output = request
    worker = Path(__file__).with_name("discovery_worker.py")
    # Spawn with an explicit allowlist: controller API keys never enter ranking
    # subprocess environments, including during interpreter startup.
    completed = subprocess.run([sys.executable, "-I", str(worker),
        str(context), str(batch), str(output)],
        env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600)
    if completed.returncode:
        raise RuntimeError(f"ranking worker exited {completed.returncode}: {completed.stderr[-1000:]}")
    print(f"portlab: ranking worker {completed.stdout.strip()}", file=sys.stderr, flush=True)
    return json.loads(output.read_text())


def _score_units(units, context, requested_workers=None):
    workers = _ranking_worker_count(requested_workers, len(units))
    print(f"portlab: scoring {len(units)} candidate packets with {workers} ranking "
          f"process{'es' if workers != 1 else ''}", file=sys.stderr, flush=True)
    if workers == 1:
        return [_score_packet(unit, context) for unit in units]
    # Balance large packets first, with stable ties, so each process receives
    # a different batch. Only the small unit descriptors repeat in batch files.
    batches, loads = [[] for _ in range(workers)], [0] * workers
    for position, (kind, rows, label) in sorted(enumerate(units),
            key=lambda item: (-len(item[1][1]), item[0])):
        target = min(range(workers), key=lambda index: (loads[index], index))
        batches[target].append({"position": position, "kind": kind,
            "members": [_member_id(row) for row in rows], "label": label})
        loads[target] += max(1, len(rows))
    with tempfile.TemporaryDirectory(prefix="portlab-ranking-") as directory:
        root = Path(directory)
        context_path = root / "context.json"
        context_path.write_text(json.dumps(context))
        requests = []
        for index, batch in enumerate(batches):
            batch_path = root / f"batch-{index}.json"
            batch_path.write_text(json.dumps(batch))
            requests.append((context_path, batch_path, root / f"scores-{index}.json"))
        # Threads only supervise subprocesses; CPU scoring runs in interpreters
        # with separate GILs. Every process completes before final selection.
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = [row for batch in pool.map(_run_ranking_batch, requests) for row in batch]
    if sorted(row.get("position", -1) for row in results) != list(range(len(units))):
        raise RuntimeError("parallel ranking returned missing or duplicate candidate packets")
    return [row["packet"] for row in sorted(results, key=lambda row: row["position"])]


def build_plan(spec, profile, workload_evidence, *, calibration, dependency_fingerprint,
               code_fingerprint=None, cached_receipts=(), ranking_workers=None):
    """Produce ranked, positive-gain packets from source-resolved profile rows.

    ``profile['opportunities']`` is the shared source-resolved function inventory.
    """
    if not isinstance(calibration, dict) or not calibration.get("complete"):
        reason = calibration.get("reason") if isinstance(calibration, dict) else None
        message = "bench-box crossing calibration is incomplete"
        if isinstance(reason, str) and reason:
            message += ": " + reason[:500]
        return _blocked("crossing-calibration-incomplete", message)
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
    weights = {}
    for item in workload_evidence.get("workloads", []):
        weights.setdefault(item.get("id"), item.get("weight", 1))
    workload_stats = {}
    source_indexes = {}
    reference_root = Path(spec.root) / spec.reference
    observation_keys = {}

    def observation_key(key):
        from .source_identity import load_index, match_frame
        if key not in observation_keys:
            path, _, tail = key.partition("::")
            function, separator, line = tail.rpartition(":")
            normalized = key
            if separator and line.isdigit():
                index = load_index(source_indexes, spec, reference_root, path)
                match = match_frame(index, function, int(line), path=path)
                # Anonymous-call shapes belong to that call, while sampled
                # time from anonymous regions belongs to the enclosing member.
                if match.identity is not None and match.contributor is None:
                    identity = match.identity
                    normalized = f"{path}::{identity.qualname}:{identity.lineno}"
            observation_keys[key] = normalized
        return observation_keys[key]

    for wid in primary_ids:
        evidence_row = evidence_by_id.get(wid) or {}
        observed = evidence_row.get("discovery_profile") or {}
        repetitions = (observed.get("py_spy") or {}).get("repetitions", [])
        edges = [{**edge, "caller": observation_key(edge["caller"]),
                  "callee": observation_key(edge["callee"])} for edge in observed.get("edges", [])]
        arguments = {observation_key(key): value for key, value in (observed.get("arguments") or {}).items()}
        returns = {observation_key(key): value for key, value in (observed.get("returns") or {}).items()}
        calls = defaultdict(int)
        for key, count in (observed.get("calls") or {}).items():
            calls[observation_key(key)] += count
        incident = defaultdict(list)
        incoming_calls = defaultdict(int)
        for position, edge in enumerate(edges):
            incoming_calls[edge.get("callee")] += int(edge.get("calls", 0) or 0)
            incident[edge.get("caller")].append(position)
            if edge.get("callee") != edge.get("caller"):
                incident[edge.get("callee")].append(position)
        samples = sorted(int(value) for value in evidence_row.get("samples_ns") or [])
        workload_stats[wid] = {
            "sample_index": _python_sample_index(repetitions, spec, reference_root, source_indexes),
            "total": sum(int(sample.get("sample_count", 0)) for sample in repetitions),
            "python": sum(int(sample.get("python_samples", 0)) for sample in repetitions),
            "native": sum(int(sample.get("native_samples", 0)) for sample in repetitions),
            "unclassified": sum(int(sample.get("unclassified_samples", 0)) for sample in repetitions),
            "weight": float(weights.get(wid, 1.0)),
            "wall": samples[len(samples) // 2] / 1e9 if samples else 0.0,
            "arguments": _observation_index(arguments), "returns": _observation_index(returns),
            "argument_values": arguments, "return_values": returns,
            "calls": dict(calls), "incoming_calls": dict(incoming_calls),
            "edges": edges, "incident": incident}
    observed_edges = [edge for stats in workload_stats.values() for edge in stats["edges"]]
    independent_count = len({(evidence_by_id.get(wid) or {}).get("source") or wid
                              for wid in primary_ids})
    normalized_vectors = {}
    source_evidence, source_records, source_cache, member_samples = {}, {}, {}, {}
    for row in members:
        source_path = Path(spec.root) / spec.reference / row["file"]
        shape_data = inspect_source(source_path, row["qualname"], lineno=row.get("line"),
                                    cache=source_cache)
        if "unresolved-source" in shape_data["hazards"]:
            return _blocked("source-evidence-incomplete", "a profiled function could not be resolved in pinned source")
        source_evidence[_member_id(row)] = shape_data
        row.update(suitability=[shape_data["shape"]], hazards=shape_data["hazards"],
                   restrictions=shape_data["hazards"], line=shape_data["line"],
                   end_line=shape_data["end_line"])
        if not shape_data["hazards"]:
            safe_for_expansion.add(_member_id(row))
        source_span = {key: shape_data[key] for key in ("line", "end_line", "source_sha256")}
        source_records[_member_id(row)] = {"file": row["file"], "qualname": row["qualname"],
            **source_span, "relevant_tests": row.get("tests", [])}
        vector = {}
        counts = {}
        for wid in primary_ids:
            stats = workload_stats[wid]
            total = stats["total"]
            contribution = stats["sample_index"].get(
                (row["file"], row["qualname"], shape_data["line"]), 0)
            counts[wid] = contribution
            if total > 0 and contribution > 0:
                vector[wid] = contribution / total
        normalized_vectors[_member_id(row)] = vector
        member_samples[_member_id(row)] = counts
    attribution = {"sample_count": sum(stats["total"] for stats in workload_stats.values()),
        "python_samples": sum(stats["python"] for stats in workload_stats.values()),
        "native_samples": sum(stats["native"] for stats in workload_stats.values()),
        "unclassified_samples": sum(stats["unclassified"] for stats in workload_stats.values()),
        "library_python_samples": sum(sum(counts.values()) for counts in member_samples.values())}
    attribution["accounted_samples"] = (attribution["python_samples"] +
        attribution["native_samples"] + attribution["unclassified_samples"])
    attribution["sample_accounting_valid"] = attribution["sample_count"] == attribution["accounted_samples"]
    if not attribution["sample_accounting_valid"]:
        return _blocked("sampling-classification-incomplete",
                        "py-spy sample totals do not match Python, native, and unclassified counts")
    if (attribution["python_samples"] > 0 and attribution["library_python_samples"] == 0):
        return _blocked("source-sampling-evidence-incomplete",
                        "Python samples could not be attributed to pinned library functions")
    if attribution["unclassified_samples"] > 0:
        return _blocked("sampling-classification-incomplete", "target samples could not be classified")
    units = _candidate_units(members, independent_count, safe_for_expansion,
                             observed_edges, normalized_vectors)
    # Workers receive one source module per task. Split any inferred subtree or
    # cluster before scoring so crossing costs and gains match executable scope.
    module_units = []
    for kind, unit_members, label in units:
        grouped = defaultdict(list)
        for member in unit_members:
            grouped[member["file"]].append(member)
        for module, scoped_members in sorted(grouped.items()):
            scoped_label = label if len(grouped) == 1 else f"{label} [{module}]"
            module_units.append((kind, scoped_members, scoped_label))
    units = module_units
    scoring_members = {_member_id(row): {key: row[key] for key in
                       ("file", "qualname", "line", "tests") if key in row} | {"id": _member_id(row)}
                       for row in members}
    context = {"source_evidence": source_evidence, "source_records": source_records,
        "members": scoring_members, "primary_ids": primary_ids,
        "workload_stats": {wid: {key: value for key, value in stats.items() if key != "sample_index"}
                           for wid, stats in workload_stats.items()},
        "member_samples": member_samples, "conversion": conversion, "ffi": ffi,
        "code_fingerprint": code_fingerprint, "dependency_fingerprint": dependency_fingerprint,
        "workload_evidence": {key: workload_evidence.get(key) for key in
            ("fingerprint", "environment_fingerprint", "policy_fingerprint")}}
    packets = _score_units(units, context, ranking_workers)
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
    primary_runtime = {}
    for packet in packets:
        for row in packet.get("workload_evidence", []):
            primary_runtime.setdefault(row["workload_id"],
                (float(row.get("weight", 1.0)), float(row.get("wall_median_seconds", 0.0))))
    total_primary_seconds = sum(weight * seconds for weight, seconds in primary_runtime.values())
    achievable_gain = sum(float(packet.get("gain_estimate_seconds", 0.0)) for packet in packets
                          if packet.get("selection") in {"selected", "cached"})
    achievable_relative = achievable_gain / total_primary_seconds if total_primary_seconds > 0 else 0.0
    if state == "actionable" and achievable_relative < 0.05:
        state = "below-final-gate-estimate"
    return {"schema": SCHEMA, "controller_assigned": True,
            "decision_state": state, "packets": packets,
            "profiling_coverage": workload_evidence.get("profiling_coverage"),
            "sampling_attribution": attribution,
            "opportunities": profile.get("opportunities", []),
            "stop_reason": ("compatible packet estimates cannot reach the 5% final gate" if state == "below-final-gate-estimate"
                            else "all eligible packets have non-positive estimated net gain" if state == "no-positive-net-gain"
                            else "all positive packets have exact matching outcome receipts" if state == "all-cached"
                            else None),
            "summary": "correlated, net-gain-ranked porting packets",
            "selection": {"positive_packets": len(selected), "overlap_policy": "greedy-member-disjoint",
                "total_achievable_gain_seconds": round(achievable_gain, 9),
                "total_primary_mix_seconds": round(total_primary_seconds, 9),
                "total_achievable_relative_gain": round(achievable_relative, 9),
                "final_gate_requirement": 0.05},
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
