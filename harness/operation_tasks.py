"""Deterministic operation tasks from measured Python and call-graph evidence.

The task list ranks places worth investigating. It never predicts a speedup or
decides whether a Rust implementation is worthwhile; the implementation
worker chooses the algorithm and native boundary.
"""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict


TASK_SCHEMA = "discovery-task-v2"


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _digest(value):
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def operation_family(qualname="", function=""):
    """Classify measured public-call roots; function names are only a fallback."""
    name = (qualname or function or "").split(".")[-1]
    if name in {"__init__", "__new__"} or (name[:1].isupper() and name.isidentifier()):
        return "construction"
    if name in {"__iter__", "__next__", "visit", "walk", "traverse"} or name.lower().endswith("visit"):
        return "traversal"
    return "processing"


def _member_keys(row):
    file_name, qualname, line = row.get("file") or "", row.get("qualname") or "", row.get("line")
    keys = {row.get("id"), f"{file_name}::{qualname}:{line}",
            f"{file_name}::{qualname}::{line}", f"{file_name}::{qualname}"}
    return {key for key in keys if key}


def _share(count, stats):
    """Convert one workload's samples into unprofiled wall-time units."""
    samples = int((stats or {}).get("total") or 0)
    wall = float((stats or {}).get("wall") or 0.0)
    weight = float((stats or {}).get("weight") or 1.0)
    count = float(count or 0)
    if samples and count and wall:
        return weight * wall * count / samples
    return 0.0


def _workload_seconds(member_id, primary_ids, workload_stats, member_samples):
    counts = member_samples.get(member_id) or {}
    seconds = {}
    for workload_id in primary_ids:
        share = _share(counts.get(workload_id, 0), workload_stats.get(workload_id))
        if share:
            seconds[workload_id] = share
    return seconds


def attribute_member_seconds(member_samples, workload_stats, primary_ids):
    """Sum each member's measured time once. Nested tasks must not add it again."""
    total = 0.0
    for member_id in member_samples:
        total += sum(_workload_seconds(member_id, primary_ids, workload_stats, member_samples).values())
    return total


def _graphs(rows, by_key, edges):
    children = {row["id"]: set() for row in rows}
    normalized_edges = []
    for edge in edges:
        caller, callee = by_key.get(edge.get("caller")), by_key.get(edge.get("callee"))
        if caller and callee:
            children[caller].add(callee)
            normalized_edges.append({**edge, "caller_member_id": caller, "callee_member_id": callee})
    return children, normalized_edges


def _reachable(root, children):
    found, pending = set(), [root]
    while pending:
        current = pending.pop()
        if current in found:
            continue
        found.add(current)
        pending.extend(sorted(children.get(current, ()), reverse=True))
    return found


def _entry_roots(by_key, workload_stats, primary_ids):
    """Match already-normalized entry identities to members.

    Counts for identities that collapse to one member stay on that member.
    Keys that are not library members are reported separately so a task is
    not labeled observed when the evidence did not resolve.
    """
    roots = {}
    unresolved = []
    for workload_id in primary_ids:
        stats = workload_stats.get(workload_id) or {}
        for key, count in (stats.get("entry_roots") or {}).items():
            calls = int(count or 0)
            if calls <= 0:
                continue
            member_id = by_key.get(key)
            if member_id is None:
                path = str(key).partition("::")[0]
                if path.startswith(("<", "~", "{")):
                    continue
                unresolved.append({"workload_id": workload_id, "identity": str(key), "calls": calls})
                continue
            bucket = roots.setdefault(workload_id, {})
            bucket[member_id] = bucket.get(member_id, 0) + calls
    return roots, unresolved


def _incoming(rows, children):
    incoming = {row["id"]: set() for row in rows}
    for parent, descendants in children.items():
        for child in descendants:
            incoming.setdefault(child, set()).add(parent)
    return incoming


def _outermost(root_ids, children):
    reachable = {root_id: _reachable(root_id, children) for root_id in root_ids}
    outer = [root_id for root_id in root_ids
             if not any(root_id in reachable[other] and root_id != other for other in root_ids)]
    return (outer or list(root_ids)), reachable


_LEAD_LIMIT = 12
_NESTED_NOTE = ("self time is included in the enclosing operation measurement "
                "and is not an additional or additive win")


def form_operation_tasks(*, members, source_evidence, member_samples, workload_stats,
                         primary_ids, observed_edges, evidence_limitations=(),
                         policy_fingerprint="", unresolved_entry_workloads=(),
                         incomplete_workloads=()):
    """Create one task per end-to-end operation and each unconnected hot region.

    Reachable helpers stay on the operation as nested investigation leads.
    An observed entry that the call graph reaches from another entry stays
    available as its own task, with the overlap marked so the times are not
    added together. Inferred roots that sit inside another inferred region
    are leads, not a second copy of the same measurement.
    """
    prepared = []
    by_id = {}
    for source in members:
        member_id = source["id"]
        by_workload = _workload_seconds(member_id, primary_ids, workload_stats, member_samples)
        keys = _member_keys(source)
        row = {**source, "id": member_id, "measured_seconds": sum(by_workload.values()),
               "by_workload": by_workload, "line": source.get("line"), "keys": keys}
        prepared.append(row)
        by_id[member_id] = row
    if not prepared:
        return []

    by_key = {key: row["id"] for row in prepared for key in row["keys"]}
    observed, unresolved = _entry_roots(by_key, workload_stats, primary_ids)
    unresolved_workloads = set(unresolved_entry_workloads) | {item["workload_id"] for item in unresolved}
    edges_by_workload = defaultdict(list)
    for edge in observed_edges:
        edges_by_workload[edge.get("workload_id")].append(edge)
    groups = {}
    for workload_id in primary_ids:
        children, edges = _graphs(prepared, by_key,
                                  edges_by_workload[None] + edges_by_workload[workload_id])
        calls = observed.get(workload_id, {})
        if calls:
            regions = [(root_id, _reachable(root_id, children), "observed-entry", None)
                       for root_id in sorted(calls)]
        else:
            incoming = _incoming(prepared, children)
            roots = [member_id for member_id, parents in incoming.items() if not parents] or list(by_id)
            outer, reachable = _outermost(roots, children)
            reason = ("observed entry identities did not match pinned source"
                      if workload_id in unresolved_workloads else
                      "workload evidence has no external-entry records")
            regions = [(root_id, reachable[root_id], "inferred-entry", reason) for root_id in outer]
        covered = set().union(*(region for _, region, _, _ in regions))
        regions.extend((row["id"], {row["id"]}, "unconnected-hot-region",
                        "the call graph does not connect this measured function to an entry")
                       for row in prepared if row["id"] not in covered and workload_id in row["by_workload"])
        for root_id, region, root_evidence, reason in regions:
            pairs = {(member_id, workload_id): by_id[member_id]["by_workload"][workload_id]
                     for member_id in region if workload_id in by_id[member_id]["by_workload"]}
            group = groups.setdefault((root_id, root_evidence, reason),
                                      {"members": set(), "pairs": {}, "calls": {}, "edges": [], "workloads": set()})
            if calls.get(root_id):
                group["calls"][workload_id] = calls[root_id]
            if pairs:
                group["members"].update(region)
                group["workloads"].add(workload_id)
                group["pairs"].update(pairs)
                group["edges"].extend(edge for edge in edges if
                    edge["caller_member_id"] in region and edge["callee_member_id"] in region)

    tasks = []
    pair_sets = []
    for (root_id, root_evidence, reason), region in groups.items():
        pairs = region["pairs"]
        if not pairs:
            continue
        root_row = by_id[root_id]
        entry_calls_by_workload = region["calls"]
        workload_ids = sorted(region["workloads"])
        measured = sum(pairs.values())
        member_seconds = defaultdict(float)
        for (member_id, _), seconds in sorted(pairs.items()):
            member_seconds[member_id] += seconds
        contributions = [(by_id[member_id], member_seconds[member_id]) for member_id in region["members"]]
        contributions.sort(key=lambda item: (-item[1], item[0]["id"]))
        group = [row for row, _seconds in contributions]
        member_ids = [row["id"] for row in group]
        files = sorted({row.get("file") for row in group if row.get("file")})
        shapes, hazards, tests, references = [], [], [], []
        for row in group:
            evidence = source_evidence.get(row["id"]) or {}
            shapes.append(evidence.get("shape") or "unclassified")
            hazards.extend(evidence.get("hazards") or [])
            tests.extend(row.get("tests") or evidence.get("relevant_tests") or [])
            if isinstance(row.get("line"), int):
                references.append({"file": row.get("file"), "qualname": row.get("qualname"),
                                   "line": row["line"], "end_line": evidence.get("end_line")})
        relevant_edges = region["edges"]
        operation = operation_family(root_row.get("qualname"), root_row.get("function"))
        name = root_row.get("qualname") or root_row.get("function") or root_row["id"]
        task_id = "task-" + _digest({"root": root_row["id"], "members": member_ids,
                                     "workloads": workload_ids, "policy": policy_fingerprint})[:16]
        limitations = list(evidence_limitations)
        fallback = any((workload_stats.get(wid) or {}).get("attribution") ==
                       "cprofile-share-fallback" for wid in workload_ids)
        sparse = any(0 < int((workload_stats.get(wid) or {}).get("total") or 0) < 30
                     for wid in workload_ids)
        calls = sum(int(value or 0) for value in entry_calls_by_workload.values())
        if root_evidence == "observed-entry" and calls <= 0:
            root_evidence = "inferred-entry"
            reason = "no positive entry-call count supported this root"
        if fallback:
            limitations.append("low-confidence cProfile share used because sampled attribution was unavailable")
        if sparse:
            limitations.append("fewer than 30 profile samples in at least one contributing workload")
        if root_evidence == "inferred-entry":
            limitations.append("entry root inferred: " + (reason or "entry evidence was incomplete"))
        elif root_evidence == "unconnected-hot-region":
            limitations.append("entry root inferred: " + reason)
        if unresolved_workloads.intersection(workload_ids):
            limitations.append("some observed entry identities on these workloads did not match pinned source")
        if any(wid in incomplete_workloads for wid in workload_ids):
            limitations.append("sys.monitoring call graph was unavailable for a contributing workload")
        if "unclassified" in shapes:
            limitations.append("unclassified source is included from measured time, not a speedup estimate")
        leads = []
        for row, seconds in contributions:
            if row["id"] == root_row["id"] or seconds <= 0:
                continue
            leads.append({"member_id": row["id"], "measured_seconds": round(seconds, 9),
                          "scope": "nested-lead", "independent": False, "note": _NESTED_NOTE})
        suggestions = [
            "Choose the algorithm, representation, native boundary, and fallback.",
            "Validate the complete public operation with paired measurements before retaining a port.",
        ]
        if leads:
            suggestions.append("Nested leads are inside this operation. Their measured time is not a separate win.")
        if "numeric-loop" in shapes or "numeric-arithmetic" in shapes:
            suggestions.append("Inspect the hot loop or arithmetic region for work that can move into one Rust call.")
        if "string-dict" in shapes:
            suggestions.append("Inspect repeated string and cache operations; include conversion and lookup costs in measurements.")
        if "object-heavy" in shapes:
            suggestions.append("Inspect object traversal and callback boundaries; compare a larger representation change with a narrow helper.")
        file_by_id = {row["id"]: row.get("file") for row in group}
        if any(file_by_id.get(edge["caller_member_id"]) != file_by_id.get(edge["callee_member_id"])
               for edge in relevant_edges):
            suggestions.append("The measured operation crosses source modules; consider whether the native boundary can cover connected helpers.")
        if hazards:
            suggestions.append("Preserve observed dynamic, callback, and control-flow behavior in the fallback and equivalence checks.")
        if fallback or sparse:
            confidence = "low"
        elif root_evidence != "observed-entry":
            confidence = "inferred"
        elif (unresolved_workloads.intersection(workload_ids) or
              any(wid in incomplete_workloads for wid in workload_ids)):
            confidence = "incomplete-evidence"
        else:
            confidence = "measured-samples"
        objective = (f"Investigate the measured {operation} operation rooted at {name} and reduce its runtime.")
        tasks.append({
            "id": task_id, "objective": objective,
            "operation": operation, "scope": "operation", "entry_root": root_row["id"],
            "root_evidence": root_evidence,
            "root_evidence_reason": reason,
            "entry_calls": calls,
            "entry_calls_by_workload": dict(sorted((key, int(value))
                                                   for key, value in entry_calls_by_workload.items())),
            "workload_ids": workload_ids, "measured_seconds": round(measured, 9),
            "confidence": confidence,
            "measurement_basis": {wid: (workload_stats.get(wid) or {}).get("attribution", "unknown")
                                  for wid in workload_ids},
            "member_ids": member_ids,
            "member_contributions": [{"member_id": row["id"], "measured_seconds": round(seconds, 9)}
                                     for row, seconds in contributions],
            "investigation_leads": leads[:_LEAD_LIMIT],
            "investigation_leads_truncated": len(leads) > _LEAD_LIMIT,
            "enclosing_entry_roots": [],
            "overlaps": [],
            "independent": True,
            "additive": True,
            "source_references": references, "call_edges": relevant_edges,
            "hazards": sorted(set(hazards)),
            "investigation_points": suggestions,
            "syntax_tags": sorted(set(shapes)), "initial_files": files,
            "relevant_tests": sorted(set(tests)), "evidence_limitations": sorted(set(limitations)),
            "reachable": all(isinstance(row.get("file"), str) and row.get("file") and
                isinstance(row.get("qualname"), str) and row.get("qualname") and
                isinstance(row.get("line"), int) for row in group),
            "advisory": True,
        })
        pair_sets.append(pairs)

    for task, pairs in zip(tasks, pair_sets):
        parents = sorted(other["entry_root"] for other in tasks
                         if other["entry_root"] != task["entry_root"]
                         and task["entry_root"] in other["member_ids"])
        task["enclosing_entry_roots"] = parents
        overlaps = []
        for other, other_pairs in zip(tasks, pair_sets):
            if other is task:
                continue
            shared_keys = set(pairs) & set(other_pairs)
            if not shared_keys:
                continue
            shared = round(sum(pairs[key] for key in shared_keys), 9)
            overlaps.append({"entry_root": other["entry_root"], "shared_measured_seconds": shared,
                             "independent": False})
        overlaps.sort(key=lambda item: item["entry_root"])
        task["overlaps"] = overlaps
        enclosed_pairs = set().union(*(set(other_pairs) for other, other_pairs in zip(tasks, pair_sets)
                                      if other["entry_root"] in parents
                                      and task["entry_root"] in other["member_ids"]))
        if task["root_evidence"] == "observed-entry" and parents and pairs.keys() <= enclosed_pairs:
            task["scope"] = "nested-lead"
            task["independent"] = False
            task["additive"] = False
            task["objective"] = (
                f"Investigate the nested {task['operation']} lead rooted at "
                f"{task['entry_root']}. Its measured time overlaps "
                f"{', '.join(task['enclosing_entry_roots'])} and is not an additional win.")
            task["evidence_limitations"] = sorted(set(task["evidence_limitations"]) | {_NESTED_NOTE})
        elif overlaps:
            task["independent"] = False
            task["additive"] = False
            task["evidence_limitations"] = sorted(set(task["evidence_limitations"]) | {
                "shared member time is measured on more than one task and is not additive"})
    tasks.sort(key=lambda task: (-task["measured_seconds"], task["entry_calls"], task["id"]))
    for rank, task in enumerate(tasks, 1):
        task["rank"] = rank
    return tasks
