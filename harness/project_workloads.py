"""Deterministic public-API workloads from literal calls in the pinned tests."""
from __future__ import annotations

import ast
import base64
import hashlib
import json
import math
import re
import subprocess
import textwrap
from collections import defaultdict, deque
from pathlib import Path


_IMPORT = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$")
_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}$")
PRIMARY_LIMIT = 3
REGRESSION_LIMIT = 1
SCREENING_SCHEMA_VERSION = 2
SELECTION_SCHEMA = "profiled-workload-selection-v3"
SELECTION_POLICY_VERSION = 3
TARGET_SUITE_REACHABILITY = 0.90
SCREENING_INITIAL_LIMIT = 32
SCREENING_REPAIR_LIMIT = 16
PRIMARY_MIX_LIMIT = 12
_MAX_UNIQUE = 500
_MAX_PARAM_CASES = 12


class _Missing:
    pass


_MISSING = _Missing()


class WorkloadSourceError(ValueError):
    """The pinned tests do not contain a public call that can be frozen."""

    def __init__(self, reason="pinned tests contain no literal public-API calls"):
        self.blocker = {"stage": "discovery", "code": "workloads-missing",
                        "reason": reason,
                        "remedy": "pass a workload manifest before acceleration"}
        super().__init__(self.blocker["reason"])


def _public_packages(spec):
    adapter = getattr(spec, "adapter", None) or {}
    names = [getattr(spec, "package", None), adapter.get("module_name"),
             *adapter.get("modules", [])]
    packages = sorted({name.split(".")[0] for name in names
                       if isinstance(name, str) and _IMPORT.fullmatch(name)})
    if not packages:
        raise WorkloadSourceError()
    return packages


def derive_workload_candidates(spec):
    """Return a bounded pool; execution screening happens in the wheel sandbox."""
    packages = _public_packages(spec)
    reference = Path(spec.root) / spec.reference
    found = []
    for relative in getattr(spec, "tests", None) or []:
        path = reference / relative
        if not path.is_file() or path.is_symlink():
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeError):
            continue
        for package in packages:
            found.extend({**item, "source": relative} for item in _module_calls(tree, package))
    unique = {}
    for item in found:
        key = _call_key(item)
        unique.setdefault(key, {**item, "key": key,
                                "size": len(key[2]) + len(key[3]) + len(key[4])})
    if not unique:
        raise WorkloadSourceError()
    return sorted(unique.values(), key=_candidate_order)[:_MAX_UNIQUE]


def _call_key(item):
    return (item["module"], item["function"],
            json.dumps(item["args"], sort_keys=True, separators=(",", ":")),
            json.dumps(item["kwargs"], sort_keys=True, separators=(",", ":")),
            json.dumps(item.get("scenario"), sort_keys=True, separators=(",", ":")))


def _candidate_order(item):
    # Complete object operation sequences carry more context than isolated
    # constructor/factory calls. Size only breaks ties within that distinction.
    return (not bool(item.get("scenario")), -item["size"], *item["key"])


def select_workloads(candidates):
    from .project_analysis import validate_workloads
    unique = sorted(candidates, key=_candidate_order)
    largest = {}
    for item in unique:
        largest.setdefault((item["module"], item["function"]), item)
    primaries = list(largest.values())[:PRIMARY_LIMIT]
    if not primaries:
        raise WorkloadSourceError("no successful, observable public-API workloads")
    primary_keys = {item["key"] for item in primaries}
    regressions = [item for item in reversed(unique) if item["key"] not in primary_keys][:REGRESSION_LIMIT]
    workloads, counts = [], {}
    for item, role, case in (
            *[(item, "primary", "valid") for item in primaries],
            *[(item, "regression", "boundary") for item in regressions]):
        key = (item["function"], role)
        counts[key] = counts.get(key, 0) + 1
        workloads.append(_workload(item, role, counts[key], case))
    return validate_workloads({"schema_version": 1, "workloads": workloads})


def _call_key(row):
    return (row.get("module"), row.get("function"),
        json.dumps(row.get("args", []), sort_keys=True, separators=(",", ":")),
        json.dumps(row.get("kwargs", {}), sort_keys=True, separators=(",", ":")),
        json.dumps(row.get("scenario"), sort_keys=True, separators=(",", ":")))


def _stable_call_key(row):
    return json.dumps(_call_key(row), separators=(",", ":"), ensure_ascii=True)


def _rejection_summary(screening):
    if not isinstance(screening, dict):
        return {}
    recorded = screening.get("rejection_summary")
    if isinstance(recorded, dict):
        return {str(key): int(value) for key, value in recorded.items()
                if isinstance(value, int) and not isinstance(value, bool)}
    counts = {}
    for row in screening.get("candidates") or []:
        if not isinstance(row, dict) or row.get("accepted"):
            continue
        category = row.get("rejection_category") or "unspecified"
        counts[category] = counts.get(category, 0) + 1
    return counts


def _resolve_hotspot_time(hotspots, spec, reference_root):
    """Map positive library self time onto canonical definition-line identities."""
    from .source_identity import (identity_id, is_library_source, load_index, match_frame)

    totals, meta, gaps = {}, {}, []
    indexes = {}
    for hotspot in hotspots or []:
        try:
            seconds = float(hotspot.get("self_seconds", hotspot.get("exclusive_seconds", 0)) or 0)
        except (AttributeError, TypeError, ValueError):
            seconds = 0.0
        if seconds <= 0:
            continue
        path = str(hotspot.get("source_path") or hotspot.get("path") or "")
        function = hotspot.get("function")
        line = hotspot.get("line") if isinstance(hotspot.get("line"), int) else -1
        if spec is None or reference_root is None or not isinstance(function, str):
            gaps.append({"path": path, "function": function, "line": line,
                         "exclusive_seconds": seconds, "code": "source-index-unavailable"})
            continue
        if not is_library_source(spec, path):
            continue
        index = load_index(indexes, spec, reference_root, path)
        matched = match_frame(index, function, line, path=path)
        if matched.identity is None:
            diagnostic = matched.diagnostic or {}
            gaps.append({"path": path, "function": function, "line": line,
                         "exclusive_seconds": seconds,
                         "code": diagnostic.get("code", "unresolved_source")})
            continue
        identity = matched.identity
        key = identity_id(identity)
        totals[key] = totals.get(key, 0.0) + seconds
        meta[key] = {"path": identity.path, "qualname": identity.qualname, "line": identity.lineno}
    return totals, meta, gaps


def workload_operation(row):
    """Name the measured public operation without guessing from setup alone."""
    if row.get("case") in {"invalid", "error", "failure"}:
        return "witness"
    scenario = row.get("scenario") if isinstance(row.get("scenario"), dict) else {}
    if scenario.get("kind") == "operations":
        if scenario.get("setup") and scenario.get("run"):
            return "combined"
        if scenario.get("setup"):
            return "construction"
    function = str(row.get("function") or "")
    if function in {"__iter__", "__next__", "visit", "walk", "traverse"} or function.lower().endswith("visit"):
        return "traversal"
    if function[:1].isupper():
        return "construction"
    return "processing"


def _input_size(row):
    """Count structured input throughout args, kwargs, and declarative scenarios."""
    def count(value, depth=0):
        if depth > 32:
            return 0
        if isinstance(value, (str, bytes, bytearray)):
            return len(value)
        if isinstance(value, dict):
            return sum(count(key, depth + 1) + count(item, depth + 1)
                       for key, item in value.items())
        if isinstance(value, (list, tuple, set, frozenset)):
            return sum(count(item, depth + 1) for item in value)
        return 1 if value is not None else 0

    return count({"args": row.get("args") or [], "kwargs": row.get("kwargs") or {},
                  "scenario": row.get("scenario") or {}})


def _screening_operation(row):
    return row["module"], row["function"], workload_operation(row)


def order_screening_candidates(workloads, *, initial=SCREENING_INITIAL_LIMIT,
                               repair=SCREENING_REPAIR_LIMIT):
    """Round-robin public APIs, taking large, small and middle inputs first."""
    groups = defaultdict(list)
    ranked = sorted(workloads, key=lambda row: (_input_size(row), _stable_call_key(row)))
    for row in ranked:
        groups[_screening_operation(row)].append(row)
    # Run stateful operations early, while giving stand-alone calls their own
    # queue even when they share the name of a scenario's setup function.
    queues = []
    for key in sorted(groups, key=lambda key: (key[2] == "construction", key[2], key[:2])):
        rows = deque(groups[key])
        spread = deque()
        while rows:
            if len(spread) == 2:
                index = len(rows) // 2
                rows.rotate(-index)
                spread.append(rows.popleft())
                rows.rotate(index)
                continue
            spread.append(rows.pop() if len(spread) % 2 == 0 else rows.popleft())
        queues.append(spread)
    ordered = []
    while queues and len(ordered) < initial + repair:
        remaining = []
        for rows in queues:
            ordered.append(rows.popleft())
            if rows:
                remaining.append(rows)
        queues = remaining
    return {"initial": ordered[:initial], "repair": ordered[initial:initial + repair]}


def select_profiled_mix(base_manifest, discovery_manifest, evidence, *,
                        suite_profile=None, spec=None, reference_root=None, screening=None,
                        max_primaries=PRIMARY_MIX_LIMIT, max_regressions=4,
                        target_reachability=TARGET_SUITE_REACHABILITY):
    """Freeze primaries by operation family, then by input size and structure.

    Function reachability is reported and is not enough to call the mix complete.
    Explicit manifests do not use this function. ``base_manifest`` stays validated.
    """
    from .project_analysis import validate_workloads
    from .source_identity import PROFILE_EVIDENCE_VERSION
    from .project_benchmark import OBSERVATION_POLICY_VERSION

    validate_workloads(base_manifest)
    discovered = validate_workloads(discovery_manifest)
    results = {row.get("id"): row for row in evidence.get("results", [])}
    suite_hotspots = (suite_profile or {}).get("hotspots") if isinstance(suite_profile, dict) else None
    suite_totals, suite_meta, suite_gaps = _resolve_hotspot_time(
        suite_hotspots, spec, reference_root)
    workload_maps = {}
    workload_gaps = []
    for candidate in discovered["workloads"]:
        profile = (results.get(candidate["id"]) or {}).get("profile") or {}
        totals, _meta, gaps = _resolve_hotspot_time(profile.get("hotspots"), spec, reference_root)
        workload_maps[candidate["id"]] = totals
        for gap in gaps:
            workload_gaps.append({**gap, "workload_id": candidate["id"]})
    discovery_union = {}
    for totals in workload_maps.values():
        for key, seconds in totals.items():
            discovery_union[key] = max(discovery_union.get(key, 0.0), seconds)
    discovery_total = sum(discovery_union.values())

    selected = []
    selected_keys = set()
    reached = set()

    def suite_reach():
        if not suite_totals:
            return 0.0
        reached_seconds = sum(seconds for key, seconds in suite_totals.items() if key in reached)
        return reached_seconds / sum(suite_totals.values())

    witnesses = []
    remaining = []
    for row in discovered["workloads"]:
        if workload_operation(row) == "witness":
            witnesses.append(dict(row))
            continue
        if workload_maps.get(row["id"]):
            remaining.append(row)
    covered_families = set()

    def rank(row):
        identities = workload_maps[row["id"]]
        novel = sum(suite_totals.get(key, 0.0) for key in identities if key not in reached)
        discovered_coverage = sum(identities.values())
        return (-novel, -discovered_coverage, _input_size(row), _stable_call_key(row))

    while len(selected) < max_primaries and remaining:
        remaining.sort(key=rank)
        choice_index = 0
        for index, row in enumerate(remaining):
            if workload_operation(row) not in covered_families:
                choice_index = index
                break
        best = remaining.pop(choice_index)
        identities = workload_maps[best["id"]]
        novel = sum(suite_totals.get(key, 0.0) for key in identities if key not in reached)
        family = workload_operation(best)
        if novel <= 0 and family in covered_families and _input_size(best) in {
                _input_size(row) for row in selected if workload_operation(row) == family}:
            continue
        addition = dict(best)
        addition["role"] = "primary"
        addition["case"] = "valid"
        selected.append(addition)
        selected_keys.add(_call_key(best))
        reached.update(identities)
        covered_families.add(family)

    def _successfully_timed(row):
        """A completed call is a regression candidate even when cProfile missed it."""
        if workload_operation(row) == "witness":
            return False
        if workload_maps.get(row["id"]):
            return True
        result = results.get(row["id"]) or {}
        samples = result.get("samples_ns") or []
        return any(isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0
                   for value in samples)

    if any(row["role"] == "primary" for row in selected):
        primary_functions = {row.get("function") for row in selected}
        regression_pool = [row for row in discovered["workloads"]
                           if _call_key(row) not in selected_keys and _successfully_timed(row)]
        regression_pool.sort(key=lambda row: (
            0 if workload_maps.get(row["id"]) else 1,
            0 if row.get("function") not in primary_functions else 1,
            -_input_size(row), _stable_call_key(row)))
        for row in regression_pool[:max_regressions]:
            addition = dict(row)
            addition["role"] = "regression"
            addition["case"] = "boundary"
            selected.append(addition)

    covered = {}
    for row in selected:
        if row["role"] != "primary":
            continue
        for key, seconds in workload_maps.get(row["id"], {}).items():
            covered[key] = max(covered.get(key, 0.0), seconds)
    covered_total = sum(covered.values())
    discovery_coverage = min(1.0, covered_total / discovery_total) if discovery_total else 0.0
    suite_resolved = sum(suite_totals.values())
    suite_reached = sum(seconds for key, seconds in suite_totals.items() if key in reached)
    reachability = suite_reached / suite_resolved if suite_resolved else 0.0
    usable = suite_hotspots is not None and suite_resolved > 0
    present_families = {workload_operation(row) for row in discovered["workloads"]
                        if workload_operation(row) != "witness" and workload_maps.get(row["id"])}
    missing_families = sorted(present_families - covered_families)
    if not usable:
        blocker_code = "suite-evidence-unusable"
        blocker_reason = "suite profile is missing or has no resolved library self time"
    elif not any(row["role"] == "primary" for row in selected):
        blocker_code = "operation-coverage-incomplete"
        blocker_reason = "no timed primary operation could be frozen"
    elif missing_families:
        blocker_code = "operation-coverage-incomplete"
        blocker_reason = "timed primary mix misses operation families: " + ", ".join(missing_families)
    else:
        blocker_code = None
        blocker_reason = None
    frozen = (validate_workloads({"schema_version": 1, "workloads": selected})
              if selected else {"schema_version": 1, "workloads": []})
    uncovered = [{"identity": key, **suite_meta[key], "self_seconds": seconds}
                 for key, seconds in sorted(suite_totals.items()) if key not in reached]
    return frozen, {"schema_version": 2, "schema": SELECTION_SCHEMA,
        "selection_policy": SELECTION_POLICY_VERSION,
        "classification_policy": PROFILE_EVIDENCE_VERSION,
        "observation_policy": OBSERVATION_POLICY_VERSION,
        "target_reachability": target_reachability,
        "discovery_workload_coverage": discovery_coverage,
        "estimated_coverage": discovery_coverage,
        "suite_cpu_reachability": reachability,
        "suite_resolved_self_seconds": suite_resolved,
        "suite_reached_self_seconds": suite_reached,
        "observed_exclusive_seconds": discovery_total,
        "covered_exclusive_seconds": covered_total,
        "uncovered_exclusive_seconds": max(0.0, discovery_total - covered_total),
        "uncovered_hotspots": uncovered,
        "operation_coverage": sorted(covered_families),
        "input_sizes": [_input_size(row) for row in selected if row["role"] == "primary"],
        "timed_library_share": discovery_coverage,
        "function_reachability": reachability,
        "correctness_witnesses": [{"id": row.get("id"), "function": row.get("function"),
                                   "case": row.get("case")} for row in witnesses],
        "observation_failures": _rejection_summary(screening),
        "attribution_gaps": [*suite_gaps, *workload_gaps],
        "rejection_summary": _rejection_summary(screening),
        "automatic_mix_complete": blocker_code is None and any(
            row["role"] == "primary" for row in frozen["workloads"]),
        "blocker_code": blocker_code, "blocker_reason": blocker_reason,
        "selected_primary_count": sum(row["role"] == "primary" for row in frozen["workloads"]),
        "selected_regression_count": sum(row["role"] == "regression" for row in frozen["workloads"]),
        **_regression_diagnostic(frozen, screening)}


def _regression_diagnostic(frozen, screening):
    """Explain a missing regression set without inventing a new stop condition.

    Coverage and observation gaps already stay diagnostic. A failed observation
    that removes every remaining candidate is reported, and the measured
    primary mix continues under that same policy.
    """
    if any(row["role"] == "regression" for row in frozen["workloads"]):
        return {"regression_diagnostic": None, "regression_continuation": None}
    failures = _rejection_summary(screening)
    if not failures:
        return {"regression_diagnostic": None, "regression_continuation": None}
    detail = ", ".join(f"{name}={count}" for name, count in sorted(failures.items()))
    return {"regression_diagnostic":
            "observation failures left no valid regression candidate (" + detail +
            "); the measured primary mix continues under the existing diagnostic policy",
            "regression_continuation": "diagnostic-only"}


def derive_workloads(spec):
    """Static candidates for inspection; live intake additionally screens them."""
    return select_workloads(derive_workload_candidates(spec))


def screen_workload_candidates(spec, candidates, reference_site, *, evidence_path):
    """Observe candidates twice in separate jailed reference-wheel processes.

    Rejected calls remain in the intake evidence. Only successful, stable,
    serializable outcomes enter the performance mix. No candidate code or model
    calls are involved in choosing this fixed workload.
    """
    from .project_analysis import execute_workloads, validate_workloads, ProjectProfiler
    from .project_package import installed_site_hash
    from .runtime import dump
    evidence_path = Path(evidence_path)
    evidence_path.parent.mkdir(parents=True, exist_ok=True)
    probe_path = evidence_path.with_name("workload-probe-input.json")
    if evidence_path.is_symlink() or probe_path.is_symlink():
        raise ValueError("workload screening artifacts must not be symlinks")
    inputs = [candidate.get("workload") or _workload(candidate, "primary", index, "valid")
              for index, candidate in enumerate(candidates, 1)]
    from .project_benchmark import OBSERVATION_POLICY_VERSION
    binding = {"schema_version": SCREENING_SCHEMA_VERSION,
        "observation_policy": OBSERVATION_POLICY_VERSION,
        "source_hash": spec.source_hash,
        "environment_lock_hash": (spec.environment_lock or {}).get("sha256"),
        "installed_site_hash": installed_site_hash(Path(reference_site)),
        "inputs": hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest(),
        "runners": {name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
                    for name in ("project_workloads.py", "project_benchmark.py", "workload_operations.py",
                                 "project_analysis.py")}}
    try:
        cached = json.loads(evidence_path.read_text())
    except (OSError, ValueError):
        cached = {}
    if (cached.get("schema_version") == SCREENING_SCHEMA_VERSION and cached.get("binding") == binding
            and len(cached.get("candidates", [])) == len(candidates)
            and any(row.get("accepted") for row in cached["candidates"])):
        return [candidate for candidate, row in zip(candidates, cached["candidates"]) if row["accepted"]]
    accepted, rows = [], []
    profiler = ProjectProfiler(spec, extra_readable=(reference_site,))

    def rejection_summary(current=()):
        counts = {}
        for row in current:
            category = row.get("rejection_category")
            if category:
                counts[category] = counts.get(category, 0) + 1
        return counts

    def write_evidence(complete):
        dump(evidence_path, {"schema_version": SCREENING_SCHEMA_VERSION, "binding": binding,
            "source_hash": spec.source_hash,
            "environment_lock_hash": (spec.environment_lock or {}).get("sha256"),
            "reference_site": str(reference_site), "process_observations": 2,
            "observation_policy": OBSERVATION_POLICY_VERSION,
            "complete": complete, "rejection_summary": rejection_summary(rows),
            "candidates": rows})

    for candidate, item in zip(candidates, inputs):
        manifest = validate_workloads({"schema_version": 1, "workloads": [item]},
                                      require_primary=False)
        dump(probe_path, manifest)
        try:
            observed = execute_workloads(spec, manifest, "reference", samples=2,
                package_root_override=reference_site, timing_mode="smoke", workload_path=probe_path,
                _profiler=profiler, require_primary=False)
        except (ValueError, TypeError, subprocess.TimeoutExpired, RuntimeError) as error:
            # Per-call invalid argument shapes and timeouts should reject one
            # discovery candidate, not abort the whole library scan. A
            # RuntimeError outside the workload's own tagged failure remains
            # an infrastructure error and must escape.
            if (isinstance(error, RuntimeError) and
                    not str(error).startswith(f"reference workload {item['id']} failed:")):
                raise
            rows.append({"workload": item, "source": candidate.get("source"),
                         "accepted": False, "rejection_category": "infrastructure",
                         "observation_code": None,
                         "reason": f"{type(error).__name__}: {str(error)[:1000]}"})
            write_evidence(False)
            continue
        results = observed.get("results", [])
        outcome = results[0].get("result", {}) if len(results) == 1 else {}
        eligible = outcome.get("status") == "return"
        category = None if eligible else outcome.get("status") or "reference-call-did-not-return"
        if category not in {None, "observation_error", "exception", "fixture_error"}:
            category = "reference-call-did-not-return"
        rows.append({"workload": item, "source": candidate.get("source"), "accepted": eligible,
                     "reason": "stable-return" if eligible else "reference-call-did-not-return",
                     "rejection_category": category,
                     "observation_code": outcome.get("observation_code"),
                     "result": outcome})
        if eligible:
            accepted.append(candidate)
        write_evidence(len(rows) == len(candidates))
    probe_path.unlink(missing_ok=True)
    if not accepted:
        raise WorkloadSourceError("no successful, stable, observable public-API workloads; "
                                  "see workload-selection.json for rejected candidates")
    return accepted


def derive_discovery_workloads(spec):
    """Build discovery-only cases from safe, literal source evidence.

    This intentionally returns its own manifest and provenance table. The
    acceptance workload file is never read or rewritten here. Unsupported files
    are recorded as unavailable evidence rather than imported or executed.
    """
    from .project_analysis import validate_workloads

    packages = _public_packages(spec)
    reference = Path(spec.root) / spec.reference
    sources = []
    for relative in sorted(getattr(spec, "tests", None) or []):
        sources.append((relative, "selected-test", 1.0))
    for dirname, kind in (("benchmarks", "benchmark"), ("benchmark", "benchmark"),
                          ("asv_benchmarks", "benchmark"), ("examples", "usage"),
                          ("usage", "usage"), ("docs/examples", "usage"),
                          ("docs", "usage")):
        root = reference / dirname
        if root.is_dir() and not root.is_symlink():
            for path in sorted(root.rglob("*")):
                if path.suffix not in ({".py", ".rst", ".md"} if kind == "usage" else {".py"}):
                    continue
                if path.is_symlink() or any(part.startswith(".") for part in path.relative_to(reference).parts):
                    continue
                sources.append((path.relative_to(reference).as_posix(), kind, 1.0))
    for path in sorted(reference.glob("README*")):
        if path.suffix in {".rst", ".md"}:
            sources.append((path.name, "usage", 1.0))
    found, unavailable = [], []
    # A workload scenario is declarative setup/run/observe data, not a shell
    # command. Reuse only explicitly declared scenario cases and preserve their
    # weight/provenance separately from the frozen acceptance manifest.
    configured = getattr(spec, "workload", None)
    if isinstance(configured, str):
        try:
            declared = json.loads((Path(spec.root) / configured).read_text(encoding="utf-8"))
            for item in declared.get("workloads", []):
                if isinstance(item, dict):
                    found.append({"module": item["module"], "function": item["function"],
                        "args": item.get("args", []), "kwargs": item.get("kwargs", {}),
                        **({"scenario": item["scenario"]} if isinstance(item.get("scenario"), dict) else {}),
                        "explicit_workload": item,
                        "source": configured, "source_kind": "declared-scenario",
                        "weight": item.get("importance_weight", 1.0)})
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError, KeyError):
            unavailable.append({"source": configured, "kind": "declared-scenario",
                                "reason": "unsupported-manifest"})
    seen_paths = set()
    for relative, kind, default_weight in sources:
        if relative in seen_paths:
            continue
        seen_paths.add(relative)
        path = reference / relative
        try:
            if not path.is_file() or path.is_symlink():
                unavailable.append({"source": relative, "kind": kind, "reason": "missing-or-unsafe"})
                continue
            if path.suffix == ".py":
                trees = [ast.parse(path.read_text(encoding="utf-8"))]
            else:
                trees = _document_examples(path)
        except (OSError, SyntaxError, UnicodeError) as error:
            unavailable.append({"source": relative, "kind": kind,
                                "reason": type(error).__name__})
            continue
        for tree in trees:
            for package in packages:
                for item in _module_calls(tree, package, discovery=True,
                                          include_module_operations=kind != "selected-test"):
                    found.append({**item, "source": relative, "source_kind": kind,
                                  "weight": default_weight})
    unique = {}
    for item in found:
        key = (item["module"], item["function"],
               json.dumps(item["args"], sort_keys=True, separators=(",", ":")),
               json.dumps(item["kwargs"], sort_keys=True, separators=(",", ":")),
               json.dumps(item.get("scenario"), sort_keys=True, separators=(",", ":")))
        origin = (item["source_kind"], item["source"])
        if key not in unique:
            unique[key] = {**item, "key": key, "origins": {}}
        prior = unique[key]
        # Repeated identical calls in one source already counted once. Merge
        # cross-file duplicates while preserving every source and its weight.
        prior["origins"].setdefault(origin, item["weight"])
        if origin < (prior["source_kind"], prior["source"]):
            prior.update(source_kind=item["source_kind"], source=item["source"])
    # The cap bounds evidence size only; unlike the old selector it does not
    # cap the number of files or selected implementation tasks.
    ordered = sorted(unique.values(), key=lambda row: (row["module"], row["function"], row["key"][2],
                                                        row["key"][3], row["key"][4]))[:_MAX_UNIQUE]
    if not ordered:
        raise WorkloadSourceError()
    workloads, provenance = [], []
    counts = {}
    for item in ordered:
        counts[item["function"]] = counts.get(item["function"], 0) + 1
        identifier = re.sub(r"[^A-Za-z0-9_.-]", "-", f"discovery-{item['function']}-{counts[item['function']]}")[:80]
        workload = ({key: value for key, value in item["explicit_workload"].items()
                     if key in {"id", "module", "function", "role", "args", "kwargs",
                         "native_observation_module", "native_calls_per_call", "native_required",
                         "projection", "case", "consume_result", "scenario"}}
                    if item.get("explicit_workload") else _workload(
                        item, "primary", counts[item["function"]], "valid"))
        # Discovery observes complete public results, including iterator APIs.
        # This only changes the derived discovery manifest.
        workload["consume_result"] = True
        if "scenario" in item:
            workload["scenario"] = item["scenario"]
        workload["id"] = identifier if _ID.fullmatch(identifier) else f"discovery-{len(workloads) + 1}"
        workloads.append(workload)
        provenance.append({"id": workload["id"], "source": item["source"],
                           "source_kind": item["source_kind"],
                           "importance_weight": sum(item["origins"].values()),
                           "sources": [{"source_kind": kind, "source": source, "importance_weight": weight}
                                       for (kind, source), weight in sorted(item["origins"].items())]})
    manifest = validate_workloads({"schema_version": 1, "workloads": workloads})
    return {"manifest": manifest, "provenance": provenance,
            "unavailable_sources": sorted(unavailable, key=lambda row: (row["source"], row["reason"]))}


def _document_examples(path):
    """Parse literal Python documentation blocks without executing the examples."""
    import doctest
    if path.stat().st_size > 256 * 1024:
        return []
    content = path.read_text(encoding="utf-8")
    blocks = []
    if path.suffix == ".md":
        blocks.extend(re.findall(r"(?ms)^ *```(?:python|py)[ \t]*\n(.*?)^ *```[ \t]*$", content))
    else:
        blocks.extend(re.findall(r"(?m)^ *\.\. (?:code-block|code):: python[ \t]*\n"
                                 r"(?:[ \t]*\n)*((?:[ \t]+[^\n]*\n|[ \t]*\n)+)", content))
    try:
        examples = doctest.DocTestParser().get_examples(content)
    except ValueError:
        examples = []
    if examples:
        blocks.append("\n".join(item.source for item in examples))
    combined = ast.Module(body=[], type_ignores=[])
    for block in blocks:
        try:
            combined.body.extend(ast.parse(textwrap.dedent(block)).body)
        except SyntaxError:
            continue
    return [combined] if combined.body else []


def _workload(item, role, index, case):
    identifier = f"{item['function']}-{role}-{index}"
    identifier = re.sub(r"[^A-Za-z0-9_.-]", "-", identifier)[:80]
    if not _ID.fullmatch(identifier):
        identifier = f"call-{role}-{index}"
    workload = {"id": identifier, "module": item["module"], "function": item["function"],
            "role": role, "args": item["args"], "kwargs": item["kwargs"],
            "native_observation_module": item["module"], "native_calls_per_call": 1,
            "native_required": True, "projection": [], "case": case, "consume_result": True}
    if "scenario" in item:
        workload["scenario"] = item["scenario"]
    return workload


def _module_calls(tree, package, *, discovery=False, include_module_operations=False):
    bound = {}
    env = {}
    found = []
    _scan_stmts(tree.body, bound, env, package, found, raises=False)
    found.extend(_operation_calls(tree, package, discovery=discovery,
                                  include_module_operations=include_module_operations))
    return found


def _scan_function(fn, bound, env, package, found):
    local_bound = dict(bound)
    _collect_imports(fn.body, package, local_bound)
    positional = [*fn.args.posonlyargs, *fn.args.args]
    for arg, default in zip(positional[-len(fn.args.defaults):], fn.args.defaults):
        resolved = _resolve(ast.Call(func=default, args=[], keywords=[]), bound, package)
        if resolved:
            local_bound[arg.arg] = ("call", *resolved)
    for case in _parametrize_cases(fn, env):
        local = dict(env)
        local.update(case)
        _scan_stmts(fn.body, local_bound, local, package, found, raises=False)


def _scan_class(node, bound, env, package, found):
    local_bound = dict(bound)
    _collect_imports(node.body, package, local_bound)
    for stmt in node.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _scan_function(stmt, local_bound, env, package, found)
        elif isinstance(stmt, ast.ClassDef):
            _scan_class(stmt, local_bound, env, package, found)


def _scan_stmts(stmts, bound, env, package, found, raises):
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _scan_function(stmt, bound, env, package, found)
        elif isinstance(stmt, ast.ClassDef):
            _scan_class(stmt, bound, env, package, found)
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            _bind_import(stmt, package, bound)
        elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            _record_tree(stmt.value, bound, env, package, found, raises)
            value = _eval(stmt.value, env)
            if value is _MISSING:
                env.pop(stmt.targets[0].id, None)
            else:
                env[stmt.targets[0].id] = value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            _record_tree(stmt.value, bound, env, package, found, raises)
            value = _eval(stmt.value, env)
            if value is _MISSING:
                env.pop(stmt.target.id, None)
            else:
                env[stmt.target.id] = value
        elif isinstance(stmt, ast.If):
            _record_tree(stmt.test, bound, env, package, found, raises)
            _scan_stmts(stmt.body, bound, dict(env), package, found, raises)
            _scan_stmts(stmt.orelse, bound, dict(env), package, found, raises)
        elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            _record_tree(stmt.iter if isinstance(stmt, (ast.For, ast.AsyncFor)) else stmt.test,
                         bound, env, package, found, raises)
            _scan_stmts(stmt.body, bound, dict(env), package, found, raises)
            _scan_stmts(stmt.orelse, bound, dict(env), package, found, raises)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            inner = raises or any(_is_raises(item.context_expr) for item in stmt.items)
            for item in stmt.items:
                _record_tree(item.context_expr, bound, env, package, found, raises)
            _scan_stmts(stmt.body, bound, env, package, found, inner)
        elif isinstance(stmt, ast.Try):
            _scan_stmts(stmt.body, bound, dict(env), package, found, raises)
            for handler in stmt.handlers:
                _scan_stmts(handler.body, bound, dict(env), package, found, raises)
            _scan_stmts(stmt.orelse, bound, dict(env), package, found, raises)
            _scan_stmts(stmt.finalbody, bound, dict(env), package, found, raises)
        else:
            _record_tree(stmt, bound, env, package, found, raises)


def _collect_imports(stmts, package, bound):
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            _bind_import(stmt, package, bound)
        elif isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While)):
            _collect_imports(stmt.body, package, bound)
            _collect_imports(stmt.orelse, package, bound)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            _collect_imports(stmt.body, package, bound)
        elif isinstance(stmt, ast.Try):
            _collect_imports(stmt.body, package, bound)
            for handler in stmt.handlers:
                _collect_imports(handler.body, package, bound)
            _collect_imports(stmt.orelse, package, bound)
            _collect_imports(stmt.finalbody, package, bound)


def _bind_import(node, package, bound):
    from .workload_operations import CALLBACKS, LITERAL_FIXTURES
    if isinstance(node, ast.Import):
        for alias in node.names:
            module = alias.name if alias.asname else alias.name.split(".")[0]
            local = alias.asname or alias.name.split(".")[0]
            if alias.asname:
                module = alias.name
            if module == package or module.startswith(package + "."):
                bound[local] = ("module", module)
            elif module == "operator":
                bound[local] = ("callback_module", module)
            elif any(name.startswith(module + ".") for name in LITERAL_FIXTURES):
                bound[local] = ("fixture", module)
        return
    if not isinstance(node, ast.ImportFrom) or node.level or not node.module:
        return
    for alias in node.names:
        if alias.name == "*" or alias.name.startswith("_"):
            continue
        if node.module == package or node.module.startswith(package + "."):
            bound[alias.asname or alias.name] = ("call", node.module, alias.name)
        elif node.module == "operator" and alias.name in CALLBACKS:
            bound[alias.asname or alias.name] = ("callback", node.module, alias.name)
        else:
            full_name = f"{node.module}.{alias.name}"
            if any(name == full_name or name.startswith(full_name + ".") for name in LITERAL_FIXTURES):
                bound[alias.asname or alias.name] = ("fixture", full_name)


def _parametrize_cases(fn, env):
    cases = [{}]
    for deco in fn.decorator_list:
        if not isinstance(deco, ast.Call) or not _decorator_name(deco.func).endswith("parametrize"):
            continue
        if len(deco.args) < 2:
            continue
        names = _eval(deco.args[0], env)
        if isinstance(names, str):
            names = [part.strip() for part in names.split(",") if part.strip()]
        if not isinstance(names, (list, tuple)) or not names or any(type(name) is not str or not name.isidentifier() for name in names):
            continue
        parameter_values = deco.args[1]
        values = _eval(parameter_values, env)
        if isinstance(parameter_values, (ast.List, ast.Tuple)) and values is _MISSING:
            values = []
            for row in parameter_values.elts:
                # Separate parameters can be replayed independently. A list or
                # tuple passed to one parameter must be known in its entirety.
                if len(names) > 1 and isinstance(row, (ast.List, ast.Tuple)):
                    values.append(tuple(_eval(item, env) for item in row.elts))
                else:
                    values.append(_eval(row, env))
        if not isinstance(values, (list, tuple)) or not values:
            continue
        rows = []
        for item in values:
            if item is _MISSING:
                continue
            if len(names) == 1:
                rows.append({names[0]: item})
            elif isinstance(item, (list, tuple)) and len(item) == len(names):
                rows.append(dict(zip(names, item)))
        if not rows:
            continue
        product = []
        if len(rows) > _MAX_PARAM_CASES:
            rows = [rows[index * (len(rows) - 1) // (_MAX_PARAM_CASES - 1)]
                    for index in range(_MAX_PARAM_CASES)]
        for row in rows:
            for base in cases:
                product.append({**base, **row})
                if len(product) >= _MAX_PARAM_CASES:
                    break
            if len(product) >= _MAX_PARAM_CASES:
                break
        cases = product or cases
    return cases


def _decorator_name(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    parts.reverse()
    return ".".join(parts)


def _is_raises(node):
    if not isinstance(node, ast.Call):
        return False
    parts = _attribute_chain(node.func)
    return bool(parts) and parts[-1] in {"raises", "assertRaises", "assertRaisesRegex"}


def _record_tree(node, bound, env, package, found, raises):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return
    if isinstance(node, ast.Call):
        _consider(node, bound, env, package, found, raises)
    for child in ast.iter_child_nodes(node):
        _record_tree(child, bound, env, package, found, raises)


def _consider(node, bound, env, package, found, raises):
    if raises:
        return
    resolved = _resolve(node, bound, package)
    if resolved is None:
        return
    arguments = _arguments(node, env)
    if arguments is None:
        return
    args, kwargs = arguments
    module, function = resolved
    found.append({"module": module, "function": function, "args": args, "kwargs": kwargs})


def _resolve(node, bound, package):
    parts = _attribute_chain(node.func)
    if not parts:
        return None
    info = bound.get(parts[0])
    if not info:
        return None
    if info[0] == "call":
        if len(parts) == 1:
            module, function = info[1], info[2]
        elif parts[1][:1].isupper():
            # ``from package import submodule as alias`` is indistinguishable
            # from an imported callable until it is used as ``alias.Class(...)``.
            module = info[1] + "." + info[2]
            if len(parts) > 2:
                module += "." + ".".join(parts[1:-1])
            function = parts[-1]
        else:
            return None
    else:
        if len(parts) < 2:
            return None
        function = parts[-1]
        module = info[1] if len(parts) == 2 else info[1] + "." + ".".join(parts[1:-1])
    if (not function.isidentifier() or function.startswith("_") or
            not _IMPORT.fullmatch(module) or
            not (module == package or module.startswith(package + "."))):
        return None
    return module, function


def _attribute_chain(node):
    parts = []
    while isinstance(node, ast.Attribute):
        if not node.attr.isidentifier():
            return None
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    parts.reverse()
    return parts


def _arguments(node, env):
    args = []
    for arg in node.args:
        value = _eval(arg, env)
        if value is _MISSING:
            return None
        args.append(_tag_input(value))
    kwargs = {}
    for keyword in node.keywords:
        if keyword.arg is None:
            value = _eval(keyword.value, env)
            if type(value) is not dict or kwargs.keys() & value.keys():
                return None
            kwargs.update({key: _tag_input(item) for key, item in value.items()})
            continue
        if not keyword.arg.isidentifier():
            return None
        if keyword.arg in kwargs:
            return None
        value = _eval(keyword.value, env)
        if value is _MISSING:
            return None
        kwargs[keyword.arg] = _tag_input(value)
    return args, kwargs


def _eval(node, env):
    if isinstance(node, ast.Constant):
        value = node.value
        if type(value) in (str, int, bool, bytes) or value is None:
            return value
        if type(value) is float and math.isfinite(value):
            return value
        return _MISSING
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        value = _eval(node.operand, env)
        if type(value) in (int, float) and type(value) is not bool:
            return -value
        return _MISSING
    if isinstance(node, ast.Name):
        return env.get(node.id, _MISSING)
    if isinstance(node, ast.Subscript):
        collection, key = _eval(node.value, env), _eval(node.slice, env)
        if (type(collection) is dict and type(key) is str or
                type(collection) in (list, tuple, str, bytes) and type(key) is int):
            try:
                return collection[key]
            except (IndexError, KeyError):
                pass
        return _MISSING
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _eval(node.left, env), _eval(node.right, env)
        if type(left) is type(right) and type(left) in (str, bytes):
            return left + right
        if type(left) is int and type(right) is int:
            return left + right
        return _MISSING
    if isinstance(node, (ast.List, ast.Tuple)):
        values = [_eval(item, env) for item in node.elts]
        if any(item is _MISSING for item in values):
            return _MISSING
        return tuple(values) if isinstance(node, ast.Tuple) else values
    if isinstance(node, ast.Dict):
        result = {}
        for key_node, value_node in zip(node.keys, node.values):
            if key_node is None:
                return _MISSING
            key = _eval(key_node, env)
            value = _eval(value_node, env)
            if type(key) is not str or value is _MISSING:
                return _MISSING
            result[key] = value
        return result
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            if isinstance(value, ast.Constant) and type(value.value) is str:
                parts.append(value.value)
            else:
                return _MISSING
        return "".join(parts)
    return _MISSING


def _tag_input(value):
    if type(value) is bytes:
        return {"$portlab": "bytes", "base64": base64.b64encode(value).decode("ascii")}
    if type(value) is tuple:
        return {"$portlab": "tuple", "items": [_tag_input(item) for item in value]}
    if type(value) is list:
        return [_tag_input(item) for item in value]
    if type(value) is dict:
        return {key: _tag_input(item) for key, item in value.items()}
    return value


def _library_origin(node, bound, package):
    """Imported package name at the root of a call or attribute chain."""
    origin = None
    while isinstance(node, (ast.Call, ast.Attribute, ast.Subscript, ast.Name)):
        if isinstance(node, (ast.Call, ast.Name)):
            candidate = node if isinstance(node, ast.Call) else ast.Call(func=node, args=[], keywords=[])
            resolved = _resolve(candidate, bound, package)
            if resolved:
                origin = origin or resolved
        if isinstance(node, ast.Name):
            break
        node = node.func if isinstance(node, ast.Call) else node.value
    return origin


def _first_iteration(stmt, env):
    """First value of a literal range or sequence, or None when the loop is open."""
    if not isinstance(stmt, ast.For) or not isinstance(stmt.target, ast.Name):
        return None
    iterator = stmt.iter
    if isinstance(iterator, ast.Call) and isinstance(iterator.func, ast.Name) and iterator.func.id == "range":
        if iterator.keywords:
            return None
        args = [_eval(arg, env) for arg in iterator.args]
        if not 1 <= len(args) <= 3 or any(type(arg) is not int for arg in args):
            return None
        start, stop, step = 0, None, 1
        if len(args) == 1:
            stop = args[0]
        elif len(args) == 2:
            start, stop = args
        else:
            start, stop, step = args
        if step == 0 or abs(stop - start) > 100_000:
            return None
        # range(-50, 100) begins at -50. Only that concrete value is replayed.
        return {stmt.target.id: start}
    if isinstance(iterator, (ast.List, ast.Tuple)) and iterator.elts:
        value = _eval(iterator.elts[0], env)
        if value is not _MISSING:
            return {stmt.target.id: value}
    return None


def _inline_literal_test_helper(fn, helpers, env):
    """Inline one straight-line sibling helper called with literal arguments."""
    if not helpers:
        return None
    body = [stmt for stmt in fn.body
            if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str))]
    if len(body) != 1 or not isinstance(body[0], ast.Expr) or not isinstance(body[0].value, ast.Call):
        return None
    call = body[0].value
    if (not isinstance(call.func, ast.Attribute) or not isinstance(call.func.value, ast.Name)
            or call.func.value.id != "self" or any(keyword.arg is None for keyword in call.keywords)):
        return None
    helper = helpers.get(call.func.attr)
    if not isinstance(helper, ast.FunctionDef) or helper.decorator_list:
        return None
    allowed = (ast.Import, ast.ImportFrom, ast.Assign, ast.Expr, ast.Assert, ast.Delete)
    helper_body = [stmt for stmt in helper.body
                   if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)
                           and isinstance(stmt.value.value, str))]
    if not helper_body or any(not isinstance(stmt, allowed) for stmt in helper_body):
        return None
    if any(isinstance(node, (ast.Await, ast.Yield, ast.YieldFrom))
           for stmt in helper_body for node in ast.walk(stmt)):
        return None
    args = helper.args
    if args.vararg or args.kwarg:
        return None
    positional = [*args.posonlyargs, *args.args]
    if positional and positional[0].arg == "self":
        positional = positional[1:]
    parameters = positional + list(args.kwonlyargs)
    if len(call.args) > len(positional):
        return None
    values = dict(env)
    assigned = {}
    for parameter, value in zip(positional, call.args):
        assigned[parameter.arg] = _eval(value, values)
    for keyword in call.keywords:
        if keyword.arg not in {parameter.arg for parameter in parameters}:
            return None
        if keyword.arg in assigned:
            return None
        assigned[keyword.arg] = _eval(keyword.value, values)
    positional_defaults = dict(zip((item.arg for item in positional[-len(args.defaults):]), args.defaults)) if args.defaults else {}
    keyword_defaults = {item.arg: value for item, value in zip(args.kwonlyargs, args.kw_defaults)
                        if value is not None}
    for parameter in parameters:
        if parameter.arg not in assigned:
            default = positional_defaults.get(parameter.arg, keyword_defaults.get(parameter.arg, _MISSING))
            if default is _MISSING:
                return None
            assigned[parameter.arg] = _eval(default, values)
    values.update(assigned)
    return helper_body, values, helper


def _operation_calls(tree, package, *, discovery=False, include_module_operations=False):
    """Translate supported straight-line test sequences, without importing tests.

    A with, try, or unsupported statement ends the current sequence. A literal
    for-loop then contributes its first value as a separate sequence and does
    not replay the remaining iterations. Fixtures, arbitrary callbacks, and
    control-flow-heavy tests require explicit scenarios.
    """
    from .workload_operations import CALLBACKS, LITERAL_FIXTURES, MAX_STEPS, validate_operations
    global_bound, global_env = {}, {}
    _collect_imports(tree.body, package, global_bound)
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            value = _eval(stmt.value, global_env)
            if value is not _MISSING:
                global_env[stmt.targets[0].id] = value
    found = []

    def scan(fn, bound, helpers=None):
        if not isinstance(fn, ast.FunctionDef) or not fn.name.startswith("test"):
            return
        for case in _parametrize_cases(fn, global_env):
            local_bound = dict(bound)
            _collect_imports(fn.body, package, local_bound)
            statements = fn.body
            initial_env = {**global_env, **case}
            inlined = _inline_literal_test_helper(fn, helpers, initial_env)
            if inlined:
                statements, initial_env, helper = inlined
                _collect_imports(helper.body, package, local_bound)
            def drive(statements, env, refs, setup, run, origin, evidence):
                def has_callback(value):
                    if isinstance(value, dict):
                        return (set(value) == {"callback"} or
                                any(has_callback(child) for child in value.values()))
                    if isinstance(value, list):
                        return any(has_callback(child) for child in value)
                    return False

                def expr(node):
                    if isinstance(node, ast.Name) and node.id in refs:
                        return {"ref": node.id}
                    if isinstance(node, ast.Name):
                        binding = local_bound.get(node.id, ())
                        if binding[:1] == ("callback",):
                            return {"callback": {"module": binding[1], "name": binding[2]}}
                    parts = _attribute_chain(node)
                    if parts:
                        binding = local_bound.get(parts[0], ())
                        if (binding[:1] == ("callback_module",) and len(parts) == 2
                                and parts[1] in CALLBACKS):
                            return {"callback": {"module": binding[1], "name": parts[1]}}
                    value = _eval(node, env)
                    if value is not _MISSING:
                        return {"literal": _tag_input(value)}
                    if isinstance(node, ast.Call):
                        parts = _attribute_chain(node.func)
                        binding = local_bound.get(parts[0], ()) if parts else ()
                        if discovery and binding[:1] == ("fixture",):
                            name = ".".join([binding[1], *parts[1:]])
                            if name in LITERAL_FIXTURES and len(node.args) == 1 and not node.keywords:
                                text = _eval(node.args[0], env)
                                if type(text) is str:
                                    return {"fixture": name, "text": text}
                        args = [expr(arg) for arg in node.args]
                        if any(kw.arg is None for kw in node.keywords):
                            raise ValueError("unpacked call")
                        kwargs = {kw.arg: expr(kw.value) for kw in node.keywords}
                        if isinstance(node.func, ast.Name) and node.func.id in {
                                "len", "list", "tuple", "dict", "sorted", "bool", "str"}:
                            if kwargs:
                                raise ValueError("unsupported builtin keywords")
                            return {"builtin": node.func.id, "args": args}
                        return {"call": expr(node.func), "args": args, "kwargs": kwargs}
                    resolved = _resolve(ast.Call(func=node, args=[], keywords=[]), local_bound, package)
                    if resolved:
                        return {"api": {"module": resolved[0], "name": resolved[1]}}
                    if isinstance(node, ast.Attribute) and not node.attr.startswith("_"):
                        return {"attribute": expr(node.value), "name": node.attr}
                    if isinstance(node, ast.Subscript):
                        # Preserve subscription of typed constructors; don't silently
                        # erase a library's __class_getitem__ behavior.
                        base = expr(node.value)
                        if "api" in base:
                            types = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
                            if any(not isinstance(arg, ast.Name) for arg in types):
                                raise ValueError("unsupported generic types")
                            return {"generic": base, "types": [arg.id for arg in types]}
                        return {"index": base, "key": expr(node.slice)}
                    if (isinstance(node, ast.Compare) and len(node.ops) == 1 and
                            isinstance(node.ops[0], (ast.In, ast.NotIn))):
                        return {"compare": "in" if isinstance(node.ops[0], ast.In) else "not_in",
                                "left": expr(node.left), "right": expr(node.comparators[0])}
                    raise ValueError("unsupported expression")

                def depends(node):
                    return any(isinstance(child, ast.Name) and child.id in refs
                               for child in ast.walk(node))

                def capture(node):
                    nonlocal evidence, origin
                    if discovery and isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
                        node = node.operand
                    root = node
                    while isinstance(root, ast.Attribute):
                        root = root.value
                    is_api_reference = (
                        _resolve(ast.Call(func=node, args=[], keywords=[]), local_bound, package) or
                        isinstance(root, ast.Name) and
                        _resolve(ast.Call(func=root, args=[], keywords=[]), local_bound, package))
                    if not isinstance(node, ast.Call) and is_api_reference:
                        # Comparing an imported function object (for example,
                        # assertIs(alias.function, function)) is not an API run.
                        return
                    call_origin = (_library_origin(node, local_bound, package)
                                   if discovery else None)
                    if not (depends(node) or call_origin):
                        return
                    try:
                        translated = expr(node)
                    except (ValueError, TypeError, KeyError):
                        return
                    origin = origin or call_origin
                    run.append({"capture": translated})
                    evidence += 1

                prefix_emitted = False

                def emit():
                    nonlocal prefix_emitted
                    if prefix_emitted or not (origin and run):
                        return
                    steps = list(run)
                    if discovery and not evidence and "evaluate" in steps[-1]:
                        steps[-1] = {"capture": steps[-1]["evaluate"]}
                    program = {"kind": "operations", "setup": list(setup), "run": steps}
                    try:
                        validate_operations(program, package)
                    except ValueError:
                        return
                    prefix_emitted = True
                    found.append({"module": origin[0], "function": origin[1], "args": [], "kwargs": {},
                                  "scenario": program})

                def remember_origin(node):
                    nonlocal origin
                    if origin is None:
                        origin = _library_origin(node, local_bound, package)

                for stmt in statements:
                    try:
                        if len(setup) + len(run) >= MAX_STEPS - 4:
                            break
                        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                            continue
                        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
                            continue
                        if isinstance(stmt, ast.For):
                            # Keep the straight-line prefix, then replay only the
                            # first concrete iteration. Later statements see the
                            # loop's final state, which this translation does not.
                            emit()
                            binding = _first_iteration(stmt, env)
                            if binding is not None:
                                # Observations stay in the prefix run. The iteration
                                # only needs the names that were constructed.
                                built = [step for step in (*setup, *run)
                                         if "assign" in step or "setitem" in step or "delitem" in step]
                                drive(stmt.body, {**env, **binding}, set(refs), built, [], origin, 0)
                            break
                        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                            target, value = stmt.targets[0], stmt.value
                            if isinstance(target, ast.Name):
                                target_name = target.id
                                try:
                                    translated = expr(value)
                                except (ValueError, TypeError, KeyError):
                                    raise
                                literal = _eval(value, env)
                                if literal is not _MISSING:
                                    # Never substitute an old literal for a newly
                                    # constructed/mutated receiver.
                                    env[target_name] = literal
                                else:
                                    env.pop(target_name, None)
                                remember_origin(value)
                                if origin is None and "fixture" not in translated:
                                    continue
                                step = {"assign": target_name, "value": translated}
                                # A method call is the operation under test, even
                                # when its arguments are literals. Construction of
                                # an imported callable stays outside the timed region.
                                method = isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
                                timed = bool(run) or (literal is _MISSING and
                                    (depends(value) or method or has_callback(translated)))
                                (run if timed else setup).append(step)
                                refs.add(target_name)
                            elif isinstance(target, ast.Subscript) and depends(target.value):
                                remember_origin(value)
                                run.append({"setitem": expr(target.value), "key": expr(target.slice),
                                            "value": expr(value)})
                            else:
                                break
                        elif isinstance(stmt, ast.Delete) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Subscript):
                            target = stmt.targets[0]
                            run.append({"delitem": expr(target.value), "key": expr(target.slice)})
                        elif isinstance(stmt, ast.Assert):
                            test = stmt.test
                            if isinstance(test, ast.Compare) and not any(isinstance(op, (ast.In, ast.NotIn)) for op in test.ops):
                                for node in [test.left, *test.comparators]:
                                    capture(node)
                            else:
                                capture(test)
                        elif isinstance(stmt, ast.Expr):
                            value = stmt.value
                            observed = (isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
                                        and isinstance(value.func.value, ast.Name) and value.func.value.id == "self"
                                        and value.func.attr.startswith("assert")
                                        and value.func.attr not in {"assertRaises", "assertRaisesRegex",
                                                                    "assertWarns", "assertWarnsRegex"})
                            if observed and value.func.attr in {"assertIn", "assertNotIn"} and len(value.args) == 2:
                                capture(ast.Compare(left=value.args[0], ops=[ast.In()],
                                                    comparators=[value.args[1]]))
                            elif observed:
                                for node in value.args:
                                    capture(node)
                            elif depends(value):
                                remember_origin(value)
                                run.append({"evaluate": expr(value)})
                            else:
                                break
                        else:
                            # with/try/async need their complete semantics.
                            break
                    except (ValueError, TypeError, KeyError):
                        break
                if not prefix_emitted:
                    emit()

            drive(statements, initial_env, set(), [], [], None, 0)

    def walk(stmts, bound):
        local_bound = dict(bound)
        _collect_imports(stmts, package, local_bound)
        for node in stmts:
            if isinstance(node, ast.ClassDef):
                class_bound = dict(local_bound)
                _collect_imports(node.body, package, class_bound)
                helpers = {item.name: item for item in node.body
                           if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                           and not item.name.startswith("test")}
                for child in node.body:
                    if isinstance(child, ast.ClassDef):
                        walk([child], class_bound)
                    elif isinstance(child, ast.FunctionDef):
                        scan(child, class_bound, helpers)
            elif isinstance(node, ast.FunctionDef):
                scan(node, local_bound)
    walk(tree.body, global_bound)
    if include_module_operations:
        scan(ast.FunctionDef(name="test_document_example", args=ast.arguments(
            posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[]),
            body=tree.body, decorator_list=[]), global_bound)
    return found
