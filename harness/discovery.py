"""Source inspection and measured operation-task planning.

This module deliberately consumes already-collected evidence. It never runs a
workload or shell command, so planning is safe to repeat and easy to test.
Shape tags remain advisory. They do not decide whether implementation runs.
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
from collections import defaultdict
from pathlib import Path

from harness.operation_tasks import attribute_member_seconds, form_operation_tasks

SCHEMA = "discovery-task-v2"
DISCOVERY_EVIDENCE_VERSION = "deterministic-operation-tasks-v1"
_POLICY_FILES = ("discovery.py", "operation_tasks.py", "project_workloads.py",
                 "project_benchmark.py", "project_workflow.py",
                 "project_writer.py", "project_checks.py", "project_profiling.py",
                 "project_review.py", "project_run_state.py", "experiment.py")
POLICY_FINGERPRINT = hashlib.sha256(b"".join(
    Path(__file__).with_name(name).read_bytes() for name in _POLICY_FILES)).hexdigest()
_ARITHMETIC_BINOPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow,
                      ast.LShift, ast.RShift, ast.BitOr, ast.BitXor, ast.BitAnd)
_HEAVY_BINOPS = (ast.Mod, ast.FloorDiv, ast.Pow, ast.LShift, ast.RShift,
                 ast.BitAnd, ast.BitXor, ast.BitOr)
HAZARDS = {"callback", "dynamic-attribute", "eval", "global-mutation", "generator",
           "async", "control-exception", "subclass-override"}


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _digest(value):
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _arithmetic_profile(nodes):
    """Count straight-line arithmetic. Field math has no Python for-loop."""
    total = heavy = 0
    for node in nodes:
        op = node.op if isinstance(node, (ast.BinOp, ast.AugAssign)) else None
        if isinstance(op, _ARITHMETIC_BINOPS):
            total += 1
            if isinstance(op, _HEAVY_BINOPS):
                heavy += 1
    return total, heavy


def _container_profile(nodes):
    """Count dict and sequence lookups. ``cache[key]`` and ``key in cache`` have no method call."""
    subscripts = memberships = 0
    for node in nodes:
        if isinstance(node, ast.Subscript):
            subscripts += 1
        elif isinstance(node, ast.Compare):
            memberships += sum(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops)
    return subscripts, memberships


def _calls_itself(target, nodes):
    if not isinstance(target, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id == target.name:
            return True
        if isinstance(func, ast.Attribute) and func.attr == target.name:
            return True
    return False


def inspect_source(path, qualname=None, *, lineno=None, cache=None):
    """Return bounded, deterministic shape and hazard evidence for a source file."""
    try:
        path = Path(path)
        document = cache.get(path) if cache is not None else None
        if document is None:
            source = path.read_bytes()
            tree = ast.parse(source)
            targets = defaultdict(list)
            def statement_lists(node):
                found = []
                for field in ("body", "orelse", "finalbody"):
                    value = getattr(node, field, None)
                    if isinstance(value, list):
                        found.append(value)
                for handler in getattr(node, "handlers", None) or []:
                    if isinstance(getattr(handler, "body", None), list):
                        found.append(handler.body)
                for case in getattr(node, "cases", None) or []:
                    if isinstance(getattr(case, "body", None), list):
                        found.append(case.body)
                return found
            def index(nodes, prefix=()):
                for child in nodes:
                    if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                        names = (*prefix, child.name)
                        targets[names].append(child)
                        index(child.body, names)
                    else:
                        for nested in statement_lists(child):
                            index(nested, prefix)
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
    arithmetic_ops, heavy_ops = _arithmetic_profile(nodes)
    # A handful of modular or shift operations is the scalar-field pattern:
    # each step is a straight line of 255-bit multiplies, not a Python loop.
    arithmetic = arithmetic_ops >= 4 or heavy_ops >= 2
    recursive = _calls_itself(target, nodes)
    subscripts, memberships = _container_profile(nodes)
    # A cache probe is membership plus subscript, or a run of subscripts.
    # One index expression is not dictionary work.
    dictionary = (memberships >= 1 and subscripts >= 1) or subscripts >= 3
    stringy = bool(names & {"str", "dict"} or dictionary or attributes & {
        "split", "join", "replace", "strip", "lstrip", "rstrip", "startswith", "endswith",
        "get", "items", "keys", "values", "setdefault"})
    if (loop_count or recursive) and (numeric or arithmetic or heavy_ops):
        shape = "numeric-loop"
    elif arithmetic and not stringy:
        shape = "numeric-arithmetic"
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


def _split_identity(key):
    path, separator, tail = str(key).partition("::")
    if not separator:
        return None
    if "::" in tail:
        qualname, line_separator, line = tail.rpartition("::")
    else:
        qualname, line_separator, line = tail.rpartition(":")
    if not line_separator or not line.isdigit() or not qualname:
        return None
    return path, qualname, int(line)


def _python_sample_index(repetitions, spec, reference_root, indexes):
    from .source_identity import load_index, map_installed_path, match_frame
    samples = defaultdict(int)
    for repetition in repetitions:
        for identity, count in (repetition.get("python_function_samples") or {}).items():
            parsed = _split_identity(identity)
            if parsed is None:
                continue
            path, function, line = parsed
            mapped = map_installed_path(spec, path) or path
            index = load_index(indexes, spec, reference_root, mapped)
            match = match_frame(index, function, line, path=mapped)
            if match.identity is not None:
                identity = match.identity
                samples[(mapped, identity.qualname, identity.lineno)] += int(count)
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
    from .source_identity import (identity_id, is_library_path, is_library_source,
                                  load_index, match_frame, source_classification)
    rows = list(inventory.get("opportunities", []))
    known = {(row.get("file"), row.get("qualname"), row.get("line")) for row in rows}
    indexes = {}
    diagnostics = inventory.setdefault("attribution_diagnostics", [])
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
            reason = source_classification(spec, relative)
            if reason or not is_library_source(spec, relative):
                if reason and is_library_path(spec, relative):
                    diagnostics.append({
                        "code": "excluded_test_source", "classification_reason": reason,
                        "path": relative, "function": function, "line": int(line),
                        "sample_count": count, "source": "py-spy-sample"})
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


def build_plan(spec, profile, workload_evidence, *, calibration=None, dependency_fingerprint=None,
               code_fingerprint=None, ranking_workers=None):
    """Build every deterministic task supported by the frozen measurements.

    Calibration and shape tags are advisory. They
    never gate task creation or estimate whether a port is worthwhile.
    """
    limitations = []
    if not isinstance(calibration, dict) or calibration.get("complete") is not True:
        limitations.append("crossing costs are implementation-specific and are measured with each candidate")
    if workload_evidence.get("complete") is not True:
        return _blocked("workload-evidence-incomplete", "frozen workload timing evidence is incomplete")

    members = []
    source_evidence = {}
    source_cache = {}
    unresolved = []
    reference_root = Path(spec.root) / spec.reference
    for source in profile.get("opportunities", []):
        if not source.get("file") or not source.get("qualname"):
            continue
        row = dict(source)
        row["id"] = _member_id(row)
        shape = inspect_source(Path(spec.root) / spec.reference / row["file"], row["qualname"],
                               lineno=row.get("line"), cache=source_cache)
        source_evidence[row["id"]] = shape
        row.update(suitability=[shape["shape"]], hazards=shape["hazards"],
                   restrictions=shape["hazards"])
        # Inspection omits the span when the function cannot be resolved.
        # The profiled line stays so measured time can still form a task.
        if "line" in shape:
            row["line"] = shape["line"]
        if "end_line" in shape:
            row["end_line"] = shape["end_line"]
        if "unresolved-source" in shape["hazards"]:
            unresolved.append(row["id"])
        members.append(row)
    if unresolved:
        limitations.append("pinned source could not be resolved for " + ", ".join(sorted(unresolved)))
    members.sort(key=lambda row: (row.get("file", ""), row.get("qualname", ""),
                                  row.get("line", 0), row["id"]))
    if not members:
        return _blocked("no-measured-primary-work", "no source-resolved library functions were measured")

    primary_ids = sorted(item["id"] for item in workload_evidence.get("workloads", [])
                         if item.get("role") == "primary")
    evidence_by_id = {row.get("id"): row for row in workload_evidence.get("results", [])}
    weights = {item.get("id"): float(item.get("weight", 1.0) or 1.0)
               for item in workload_evidence.get("workloads", []) if item.get("id")}
    workload_stats, member_samples, edge_rows = {}, {}, []
    identity_indexes = {}
    unresolved_entries = []
    incomplete_workloads = []

    def normalize_key(key):
        """Map an installed or qualified frame onto the pinned definition identity.

        Returns ``(canonical_key, status)`` where status is ``matched``,
        ``external``, or ``unresolved``. Call counts stay attached to the
        canonical key so several raw frames can sum onto one member.
        """
        from .source_identity import (is_library_path, is_library_source, load_index,
                                      map_installed_path, match_frame)
        parsed = _split_identity(key)
        if parsed is None:
            return key, "external"
        path, function, line = parsed
        mapped = map_installed_path(spec, path) or path
        library = (is_library_source(spec, mapped) or is_library_source(spec, path)
                   or is_library_path(spec, mapped) or is_library_path(spec, path))
        if not library:
            return key, "external"
        index = load_index(identity_indexes, spec, reference_root, mapped)
        match = match_frame(index, function, line, path=mapped)
        if match.identity is None and mapped != path:
            index = load_index(identity_indexes, spec, reference_root, path)
            match = match_frame(index, function, line, path=path)
        if match.identity is None:
            return key, "unresolved"
        identity = match.identity
        return f"{identity.path}::{identity.qualname}:{identity.lineno}", "matched"

    monitoring_gap = False
    for workload_id in primary_ids:
        record = evidence_by_id.get(workload_id) or {}
        observed = record.get("discovery_profile") or {}
        if observed.get("complete") is not True:
            monitoring_gap = True
            incomplete_workloads.append(workload_id)
        repetitions = ((observed.get("py_spy") or {}).get("repetitions") or [])
        sample_index = _python_sample_index(repetitions, spec, reference_root, identity_indexes)
        total_samples = sum(int(row.get("sample_count", 0) or 0) for row in repetitions)
        samples_ns = sorted(int(value) for value in record.get("samples_ns") or [])
        attribution = "py-spy-samples"
        sampled_members = {(row.get("file"), row.get("qualname"), row.get("line"))
                           for row in members}
        has_attributed_library_samples = any(key in sampled_members and count > 0
                                             for key, count in sample_index.items())
        if total_samples <= 0 or not has_attributed_library_samples:
            # cProfile's absolute time is instrumented and must not be treated
            # as wall time. Its within-workload shares are a lower-confidence
            # fallback applied to the unprofiled wall measurement.
            profiled = {}
            for member in members:
                for item in member.get("workloads") or []:
                    if item.get("id") == workload_id:
                        seconds = float(item.get("exclusive_seconds") or 0.0)
                        if seconds > 0:
                            profiled[member["id"]] = profiled.get(member["id"], 0.0) + seconds
            profile_total = (record.get("profile") or {}).get("profile_total_seconds")
            if profile_total is None:
                # Historical evidence may only contain attributed member times.
                profile_total = sum(profiled.values())
            if (profiled and isinstance(profile_total, (float, int))
                    and math.isfinite(profile_total) and profile_total > 0):
                attribution = "cprofile-share-fallback"
                # The total includes non-library Python, builtins and native
                # dependency calls. A library-only denominator would promote
                # every thin wrapper to the entire cost of its operation.
                denominator = max(profile_total, sum(profiled.values()))
                for member_id, seconds in profiled.items():
                    member_samples.setdefault(member_id, {})[workload_id] = seconds / denominator
                total_samples = 1
                sample_index = {}
        root_counts = defaultdict(int)
        for key, count in (observed.get("entry_roots") or {}).items():
            canonical, status = normalize_key(key)
            if status == "matched":
                root_counts[canonical] += int(count or 0)
            elif status == "unresolved":
                unresolved_entries.append({"workload_id": workload_id, "identity": str(key),
                                           "calls": int(count or 0)})
        workload_stats[workload_id] = {
            "total": total_samples, "wall": samples_ns[len(samples_ns) // 2] / 1e9 if samples_ns else 0.0,
            "weight": weights.get(workload_id, 1.0), "entry_roots": dict(root_counts),
            "attribution": attribution}
        for key, count in sample_index.items():
            member_id = next((row["id"] for row in members
                if row.get("file") == key[0] and row.get("qualname") == key[1] and row.get("line") == key[2]), None)
            if member_id is not None:
                member_samples.setdefault(member_id, {})[workload_id] = (
                    member_samples.get(member_id, {}).get(workload_id, 0) + int(count))
        for edge in observed.get("edges") or []:
            caller, _caller_status = normalize_key(edge.get("caller", ""))
            callee, _callee_status = normalize_key(edge.get("callee", ""))
            edge_rows.append({**edge, "caller": caller, "callee": callee,
                              "workload_id": workload_id})

    if monitoring_gap:
        limitations.append("sys.monitoring call graph was unavailable for at least one workload")
    if unresolved_entries:
        shown = ", ".join(sorted({item["identity"] for item in unresolved_entries})[:6])
        limitations.append("observed entry identities did not match pinned source after normalization: " + shown)
    if not any(stats["total"] and stats["wall"] for stats in workload_stats.values()):
        return _blocked("sampled-timing-evidence-incomplete",
                        "no usable unprofiled workload timing and sample counts were captured")
    tasks = form_operation_tasks(members=members, source_evidence=source_evidence,
        member_samples=member_samples, workload_stats=workload_stats, primary_ids=primary_ids,
        observed_edges=edge_rows, evidence_limitations=limitations,
        policy_fingerprint=POLICY_FINGERPRINT,
        unresolved_entry_workloads=sorted({item["workload_id"] for item in unresolved_entries}),
        incomplete_workloads=sorted(set(incomplete_workloads)))
    if not tasks:
        return _blocked("no-measured-primary-work", "measured workload samples did not map to library functions")

    measured_total = sum(task["measured_seconds"] for task in tasks)
    member_total = attribute_member_seconds(member_samples, workload_stats, primary_ids)
    operation_tasks = sum(task.get("scope") == "operation" for task in tasks)
    nested_tasks = sum(task.get("scope") == "nested-lead" for task in tasks)
    lead_count = sum(len(task.get("investigation_leads") or []) for task in tasks)
    entry_calls = sum(sum(stats["entry_roots"].values()) for stats in workload_stats.values())
    return {"schema": SCHEMA, "controller_assigned": True, "decision_state": "actionable",
        "tasks": tasks, "profiling_coverage": workload_evidence.get("profiling_coverage"),
        "sampling_attribution": {"sampled_workloads": len(workload_stats),
            "entry_roots": sum(len(stats["entry_roots"]) for stats in workload_stats.values()),
            "entry_root_calls": entry_calls,
            "unresolved_entry_roots": unresolved_entries,
            "ranked_tasks": len(tasks),
            "operation_tasks": operation_tasks,
            "nested_lead_tasks": nested_tasks,
            "investigation_leads": lead_count,
            "measured_member_seconds": round(member_total, 9),
            "task_measured_seconds_sum_overlaps": round(measured_total, 9)},
        "opportunities": profile.get("opportunities", []), "stop_reason": None,
        "summary": "measured operation tasks ranked; nested lead time is not an additional win",
        "selection": {"tasks": len(tasks), "operation_tasks": operation_tasks,
            "nested_lead_tasks": nested_tasks, "investigation_leads": lead_count,
            "overlap_policy": "nested-measurements-are-not-additive",
            "measured_member_seconds": round(member_total, 9),
            "measured_primary_seconds_sum_overlapping_tasks": round(measured_total, 9)},
        "evidence_limitations": limitations,
        "evidence_fingerprints": {key: workload_evidence.get(key) for key in
            ("fingerprint", "environment_fingerprint", "policy_fingerprint")},
        "attribution_diagnostics": list(profile.get("attribution_diagnostics") or [])}


def _blocked(code, reason):
    blocker = {"stage": "discovery", "code": code, "reason": reason,
               "remedy": "collect deterministic timing and source-attribution evidence for the frozen workload mix"}
    return {"schema": SCHEMA, "decision_state": "blocked", "tasks": [],
            "opportunities": [], "blocker": blocker}
