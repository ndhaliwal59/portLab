"""Source-independent profiling, workload validation, and acceptance gates."""
from __future__ import annotations

from dataclasses import asdict
import ast
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import statistics
import json
import subprocess

from .project_build import BuildBlocker, controller_installer_root
from .runtime import ROOT, clean_env, dump
from .sandbox import sandbox_for
from .source_identity import (
    identity_id, is_library_source, load_index,
    map_installed_path, match_frame, pinned_source_file, profile_metadata,
    python_identity, sorted_frames, fsum_seconds,
)


WORKLOADS = {"schema_version": 1, "workloads": []}
_IMPORT = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$")
MAX_NATIVE_CALLS_PER_PUBLIC_CALL = 10_000


def validate_workloads(value):
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise ValueError("workload manifest schema_version must be 1")
    items = value.get("workloads")
    if not isinstance(items, list) or not items:
        raise ValueError("at least one public-API workload is required")
    seen = set()
    clean = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("each workload must be an object")
        allowed = {"id", "module", "function", "role", "args", "kwargs",
                   "native_observation_module", "native_calls_per_call", "native_required",
                   "projection", "case", "consume_result", "scenario"}
        if set(item) - allowed:
            raise ValueError("workload contains an unsupported field")
        identifier, module, function = item.get("id"), item.get("module"), item.get("function")
        if not isinstance(identifier, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}", identifier):
            raise ValueError("workload ID is invalid")
        if identifier in seen:
            raise ValueError("workload IDs must be unique")
        seen.add(identifier)
        if not isinstance(module, str) or not _IMPORT.fullmatch(module):
            raise ValueError(f"invalid workload module: {module!r}")
        if not isinstance(function, str) or not function.isidentifier():
            raise ValueError("workload function must be an identifier")
        role = item.get("role")
        if role not in ("primary", "regression"):
            raise ValueError("workload role must be primary or regression")
        args, kwargs = item.get("args", []), item.get("kwargs", {})
        if not isinstance(args, list) or not isinstance(kwargs, dict):
            raise ValueError("workload args and kwargs must be JSON arrays and objects")
        observation = item.get("native_observation_module", module)
        if not isinstance(observation, str) or not _IMPORT.fullmatch(observation):
            raise ValueError("native_observation_module must be an importable module name")
        per_call = item.get("native_calls_per_call", 1)
        if type(per_call) is not int or per_call < 0 or per_call > MAX_NATIVE_CALLS_PER_PUBLIC_CALL:
            raise ValueError(f"native_calls_per_call must be an integer from 0 to {MAX_NATIVE_CALLS_PER_PUBLIC_CALL}")
        required = item.get("native_required", True)
        if type(required) is not bool:
            raise ValueError("native_required workloads need a positive native call expectation")
        case = item.get("case", "valid")
        if case not in {"valid", "invalid", "boundary", "fallback"}:
            raise ValueError("workload case must be valid, invalid, boundary, or fallback")
        if case == "fallback" and (required or role != "regression"):
            raise ValueError("fallback workloads must be regression cases with native execution disabled")
        if required and per_call == 0:
            raise ValueError("native_required workloads need a positive native call expectation")
        projection = item.get("projection", [])
        if not isinstance(projection, list) or any(not isinstance(op, dict) or
                set(op) not in ({"attribute"}, {"index"}) or
                ("attribute" in op and (not isinstance(op["attribute"], str) or not op["attribute"].isidentifier())) or
                ("index" in op and type(op["index"]) is not int) for op in projection):
            raise ValueError("projection must be a list of attribute or integer index operations, "
                             "for example [{\"index\": 0}] or [{\"attribute\": \"value\"}]")
        consume_result = item.get("consume_result", False)
        if type(consume_result) is not bool:
            raise ValueError("consume_result must be a boolean")
        scenario = item.get("scenario")
        if scenario is not None:
            if (not isinstance(scenario, dict) or
                    set(scenario) - {"module", "setup", "run", "observe"} or
                    not isinstance(scenario.get("module"), str) or
                    not _IMPORT.fullmatch(scenario["module"]) or
                    any(not isinstance(scenario.get(name), str) or not scenario[name].isidentifier()
                        for name in ("setup", "run", "observe"))):
                raise ValueError("scenario must name an importable module and setup, run, observe functions")
        normalized = {"id": identifier, "module": module, "function": function, "role": role,
                      "args": args, "kwargs": kwargs, "native_observation_module": observation,
                      "native_calls_per_call": per_call, "native_required": required,
                      "projection": projection, "case": case}
        if "consume_result" in item:
            normalized["consume_result"] = consume_result
        if scenario is not None:
            normalized["scenario"] = scenario
        clean.append(normalized)
    if not any(item["role"] == "primary" for item in clean):
        raise ValueError("at least one primary workload is required")
    return {"schema_version": 1, "workloads": clean}


def workload_hash(value):
    return hashlib.sha256(json.dumps(validate_workloads(value), sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def _public_workload_hash(value):
    """Hash public API inputs independently from candidate-native call expectations."""
    frozen = validate_workloads(value)
    for item in frozen["workloads"]:
        item.pop("native_calls_per_call", None)
        item.pop("native_required", None)
    return hashlib.sha256(json.dumps(frozen, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def interval(values):
    ordered = sorted(values)
    return [ordered[int(.025 * (len(ordered) - 1))], ordered[int(.975 * (len(ordered) - 1))]]


def ratios(before, after, seed=731):
    rng = random.Random(seed)
    samples = [statistics.median(rng.choices(before, k=len(before))) /
               statistics.median(rng.choices(after, k=len(after))) for _ in range(1500)]
    return statistics.median(before) / statistics.median(after), interval(samples)


def paired_ratios(before, after, *, draws=1500, seed=731):
    """Bootstrap aligned reference/candidate process pairs together."""
    if len(before) != len(after) or not before:
        raise ValueError("paired timing samples must have matching non-empty lengths")
    rng = random.Random(seed)
    indices = range(len(before))
    samples = []
    for _ in range(draws):
        chosen = rng.choices(indices, k=len(before))
        samples.append(statistics.median(before[i] for i in chosen) /
                       statistics.median(after[i] for i in chosen))
    return (statistics.median(before) / statistics.median(after), interval(samples))


PROJECT_PAIRED_PROCESS_SAMPLES = 405
# Project-library timings show substantial process-to-process variance. Search
# retains a candidate on a supported primary gain unless a regression is
# supported; final acceptance uses five times as many pairs to resolve
# inconclusive fallback intervals without changing the 5% guard.
PROJECT_SEARCH_PROCESS_SAMPLES = 81
PROJECT_SEARCH_TIMING_BATCHES = 3
PROJECT_FINAL_TIMING_BATCHES = 9


def paired_compare(reference, candidate, *, minimum_improvement=.05, max_regression=.05):
    """Paired bootstrap over the frozen performance mix.

    Correctness witnesses still have to match exactly, but only primary rows
    represent the declared performance mix. A final pass needs evidence for
    the overall target and evidence that every measured mix row avoids a
    greater-than-limit slowdown on any timed case. Wide intervals are inconclusive.
    """
    before = {row["id"]: row for row in reference["results"]}
    after = {row["id"]: row for row in candidate["results"]}
    if not before or before.keys() != after.keys():
        raise ValueError("reference and candidate workload sets differ")
    by_id = {row["id"]: row for row in reference["workloads"]["workloads"]}
    if (len(before) != len(reference["results"]) or len(after) != len(candidate["results"])
            or len(by_id) != len(reference["workloads"]["workloads"])
            or before.keys() != by_id.keys()):
        raise ValueError("comparison requires exactly one result for every frozen workload")
    pair_sample_count = len(next(iter(before.values())).get("samples_ns", []))
    cases, accepted_metrics = [], []
    for identifier in sorted(before):
        a, b = before[identifier], after[identifier]
        role = by_id[identifier]["role"]
        a_samples, b_samples = a["samples_ns"], b["samples_ns"]
        sample_count = len(a_samples)
        if (sample_count < 9 or sample_count != pair_sample_count or
                len(b_samples) != sample_count or any(
                not math.isfinite(float(n)) or n <= 0 for n in (*a_samples, *b_samples))):
            raise ValueError("each workload requires at least nine paired positive finite timing samples")
        speedup, speedup_ci = paired_ratios(a_samples, b_samples)
        a_rss, b_rss = a["peak_rss_bytes"], b["peak_rss_bytes"]
        if a_rss <= 0 or b_rss <= 0:
            raise ValueError("peak RSS samples must be positive")
        before_rss = a.get("peak_rss_samples", [a_rss] * sample_count)
        after_rss = b.get("peak_rss_samples", [b_rss] * sample_count)
        if len(before_rss) != sample_count or len(after_rss) != sample_count:
            raise ValueError("each workload requires one peak RSS sample per paired process")
        memory_ratio, memory_ci = ratios(before_rss, after_rss)
        memory_improvement = 1 - 1 / memory_ratio
        regression_threshold = 1 / (1 + max_regression)
        cases.append({"id": identifier, "role": role, "speedup": speedup,
                      "speedup_ci95": speedup_ci, "runtime_improvement": 1 - 1 / speedup,
                      "reference_median_ns": statistics.median(a_samples),
                      "candidate_median_ns": statistics.median(b_samples),
                      "regression_speedup_threshold": regression_threshold,
                      "regression_supported": speedup_ci[1] < regression_threshold,
                      "reference_peak_rss_bytes": a_rss, "candidate_peak_rss_bytes": b_rss,
                      "memory_improvement": memory_improvement,
                      "memory_improvement_ci95": [1 - 1 / memory_ci[0], 1 - 1 / memory_ci[1]]})
    performance_cases = [case for case in cases if case["role"] == "primary"]
    performance_ids = [case["id"] for case in performance_cases]
    regression_threshold = 1 / (1 + max_regression)
    for case in cases:
        case["within_regression_limit"] = case["speedup_ci95"][0] >= regression_threshold
        case["regression_status"] = ("within-limit" if case["within_regression_limit"] else
            "supported-regression" if case["regression_supported"] else "inconclusive")
    regressions = [case["id"] for case in cases if case["regression_supported"]]
    inconclusive = [case["id"] for case in cases if not case["within_regression_limit"]
                    and not case["regression_supported"]]
    calibration_incomplete = [identifier for identifier in before
        if before[identifier].get("timing_target_met") is False or
           after[identifier].get("timing_target_met") is False]
    # Sum only the frozen performance mix. Invalid and fallback witnesses stay
    # in correctness comparison, but cannot improve the aggregate by adding
    # cheap or unrepresentative cases.
    reference_total = sum(case["reference_median_ns"] for case in performance_cases)
    candidate_total = sum(case["candidate_median_ns"] for case in performance_cases)
    rng = random.Random(731)
    draws = []
    for _ in range(1500):
        chosen = rng.choices(range(pair_sample_count), k=pair_sample_count)
        paired_totals = [0.0, 0.0]
        for key in performance_ids:
            paired_totals[0] += statistics.median(before[key]["samples_ns"][i] for i in chosen)
            paired_totals[1] += statistics.median(after[key]["samples_ns"][i] for i in chosen)
        draws.append(paired_totals[0] / paired_totals[1])
    overall_ci = interval(draws)
    minimum_speedup = 1 / (1 - minimum_improvement)
    overall_passed = overall_ci[0] >= minimum_speedup
    accepted_metrics = ([{"metric": "overall-runtime", "improvement": 1 - 1 / overall_ci[0]}]
                        if overall_passed else [])
    overall = {"available": True, "speedup": reference_total / candidate_total,
               "speedup_ci95": overall_ci,
               "runtime_improvement": 1 - candidate_total / reference_total,
               "reference_total_ns": reference_total, "candidate_total_ns": candidate_total,
               "workload_ids": performance_ids, "workload_count": len(performance_ids),
               "invocations_per_workload": 1,
               "method": "ratio_of_summed_median_runtimes",
               "ci95_method": "paired bootstrap of alternating reference/candidate process rounds and summed workload medians",
               "minimum_speedup_required": minimum_speedup,
               "improvement_supported": overall_passed,
               "timing_calibration_complete": not calibration_incomplete,
               "scope": "Frozen primary performance mix, one invocation per workload; sum of independently measured medians. Not a universal library or application speedup."}
    return {"passed": overall_passed and not regressions and not inconclusive and not calibration_incomplete,
            "overall": overall,
            "accepted_metrics": accepted_metrics, "regressions": regressions,
            "inconclusive_regression_cases": inconclusive,
            "timing_calibration_incomplete": calibration_incomplete, "cases": cases,
            "policy": {"minimum_improvement": minimum_improvement,
                       "max_regression": max_regression,
                       "regression_speedup_threshold": regression_threshold,
                       "regression_rule": "a final pass requires the lower endpoint of every timed-case 95% speedup CI to meet the non-inferiority threshold; intervals crossing it are inconclusive",
                       "speedup_definition": "reference runtime divided by candidate runtime; values below 1 are slower",
                       "gate_metric": "runtime",
                       "performance_mix_role": "primary",
                       "correctness_witnesses_included_in_aggregate": False,
                       "peak_rss_status": "process-level diagnostic; not attributed to a single workload"}}


def summarize_performance(performance):
    """Present the whole frozen mix alongside every primary workload.

    Historical comparisons containing ratios alone cannot recover a total
    runtime. Keep that absence explicit instead of averaging their speedups.
    """
    comparison = performance.get("comparison") or {}
    return {
        "overall": comparison.get("overall") or {"available": False,
            "reason": "Historical comparison has no aggregate timings; original reference/candidate samples are required."},
        "targeted_workloads": [{key: case[key] for key in (
            "id", "speedup", "speedup_ci95", "runtime_improvement",
            "reference_median_ns", "candidate_median_ns") if key in case}
            for case in comparison.get("cases", []) if case.get("role") == "primary"],
        "workload_hash": performance.get("workload_hash"),
        "candidate_wheel_sha256": performance.get("candidate_wheel_sha256"),
    }


def rank_hotspots(report, *, stop_threshold=.01):
    rows = report.get("hotspots", [])
    total_cpu = sum(max(0.0, row.get("self_seconds", row.get("cumulative_seconds", 0))) for row in rows)
    opportunities = []
    for row in rows:
        seconds = max(0.0, row.get("self_seconds", row.get("cumulative_seconds", 0)))
        share = min(1.0, max(0.0, seconds / total_cpu)) if total_cpu else 0
        # Amdahl upper bound: assume an unrealistically free native kernel.
        # Researchers must lower the estimate for conversion and API overhead.
        opportunities.append({**row, "suite_profile_share": share,
            "suite_profile_return_hint": share * .25})
    opportunities.sort(key=lambda row: (-row["suite_profile_return_hint"],
                                        row["path"], row["line"], row["function"]))
    for index, row in enumerate(opportunities, 1):
        row["rank"] = index
    allocations = sorted(report.get("allocation_sites", []),
                         key=lambda row: (-row["bytes"], row["path"] or "", row["line"]))
    total_allocations = sum(row["bytes"] for row in allocations)
    for row in allocations:
        row["share"] = row["bytes"] / total_allocations if total_allocations else 0
        row["suite_memory_return_hint"] = row["share"] * .25
    best_cpu = max((row["suite_profile_return_hint"] for row in opportunities), default=0)
    best_memory = max((row["suite_memory_return_hint"] for row in allocations), default=0)
    best = max(best_cpu, best_memory)
    return {"opportunities": opportunities, "allocation_sites": allocations,
            "stop": False,
            "best_suite_profile_hint": best,
            "reason": None,
            "stop_threshold": stop_threshold,
            "ranking_only": True}


def workload_profile_opportunities(profile, attribution, *, stop_threshold=.01,
                                   max_profile_overhead=10.0, conservative_fraction=1.0):
    """Estimate per-workload removable CPU from direct workload profiles.

    The unprofiled median wall time is the denominator. Per-function cProfile
    self time, adjusted by the measured profiler overhead, ranks regions and
    can support the 1% stop decision only when all workload evidence is
    complete and reliable. It is never treated as a candidate speedup.
    """
    workload_rows = {row.get("id"): row for row in attribution.get("results", [])}
    opportunities = []
    # Union suite and public-workload profiles: a workload-only hot function
    # is still a valid target even when the test suite never reaches it.
    hotspot_index = {}
    for hotspot in profile.get("hotspots", []):
        hotspot_index[(hotspot.get("path"), hotspot.get("function"))] = hotspot
    for workload in workload_rows.values():
        for hotspot in (workload.get("profile") or {}).get("hotspots", []):
            path = hotspot.get("source_path")
            if path:
                hotspot_index.setdefault((path, hotspot.get("function")), {
                    "path": path, "line": hotspot.get("line"),
                    "function": hotspot.get("function"), "source": "public-workload"})
    for hotspot in hotspot_index.values():
        path, line, function = hotspot.get("path"), hotspot.get("line"), hotspot.get("function")
        estimates = []
        for workload_id, workload in workload_rows.items():
            diagnostic = workload.get("profile") or {}
            wall = statistics.median(workload.get("samples_ns", [])) / 1_000_000_000 if workload.get("samples_ns") else 0
            ratio = diagnostic.get("profile_overhead_ratio")
            rows = diagnostic.get("hotspots", [])
            matches = [row for row in rows if row.get("source_path") == path and
                       row.get("line") == line and row.get("function") == function]
            reliable = (wall > 0 and isinstance(ratio, (int, float)) and
                        math.isfinite(ratio) and ratio <= max_profile_overhead and bool(matches))
            self_seconds = max((float(row.get("self_seconds", 0)) for row in matches), default=0)
            # This is a ranking screen, not a speedup prediction or a veto.
            # Candidate measurements decide whether the region is worthwhile.
            corrected_self = (self_seconds / max(1.0, float(ratio))
                              if reliable else None)
            bound = min(1.0, corrected_self / wall * conservative_fraction) if reliable else None
            estimates.append({"workload_id": workload_id, "role": workload.get("role"),
                "median_wall_seconds": wall, "unprofiled_median_wall_seconds": wall,
                "diagnostic_profiled_wall_seconds": diagnostic.get("profiled_wall_seconds"),
                "diagnostic_profile_sample_count": 1 if diagnostic else 0,
                "profile_overhead_ratio": ratio,
                "self_seconds": self_seconds if matches else None,
                "overhead_adjusted_self_seconds": corrected_self,
                "conservative_fraction": conservative_fraction,
                "bound_formula": "min(1, overhead_adjusted_self_seconds / unprofiled_median_wall_seconds * conservative_fraction)",
                "bound_semantics": "screening hint for an experiment, not measured candidate speedup or a hard opportunity limit",
                "conservative_return_bound": bound, "reliable": reliable})
        primary = [row for row in estimates if row["role"] == "primary" and row["reliable"]]
        best = max((row["conservative_return_bound"] for row in primary), default=0.0)
        region_id = f"{path}::{function}"
        opportunities.append({"region_id": region_id, "path": path, "line": line, "function": function,
                              "workload_estimates": estimates,
                              "estimated_runtime_return": best,
                              "workload_ids": [row["workload_id"] for row in estimates]})
    opportunities.sort(key=lambda row: (-row["estimated_runtime_return"],
                                        row["path"] or "", row["line"] or 0,
                                        row["function"] or ""))
    for index, row in enumerate(opportunities, 1):
        row["rank"] = index
    primary_ids = {identifier for identifier, row in workload_rows.items()
                   if row.get("role") == "primary"}
    evidence_complete = bool(primary_ids) and all(
        len(workload_rows[identifier].get("samples_ns", [])) == 9 and
        isinstance(workload_rows[identifier].get("profile"), dict) and
        workload_rows[identifier].get("timing_target_met") is True
        for identifier in primary_ids)
    best = max((row["estimated_runtime_return"] for row in opportunities), default=0)
    # A usable profile for one case cannot rule out an opportunity in another
    # primary case. Regression-only cases need correctness/regression checks,
    # but are not performance witnesses and do not justify stopping the search.
    reliable_primary_ids = {row["workload_id"] for item in opportunities
                            for row in item["workload_estimates"]
                            if row["role"] == "primary" and row["reliable"]}
    primary_evidence_complete = bool(primary_ids) and primary_ids <= reliable_primary_ids
    stop = evidence_complete and primary_evidence_complete and (best < stop_threshold)
    if not evidence_complete or (not primary_evidence_complete and best < stop_threshold):
        reason = "per-workload attribution is incomplete or too noisy to make a stopping decision"
        decision_state = "insufficient-evidence"
    elif stop:
        reason = "all measured per-workload CPU opportunity hints are below the stop threshold"
        decision_state = "no-worthwhile-opportunity"
    else:
        reason = None
        decision_state = "actionable-opportunity"
    return {"opportunities": opportunities, "stop": stop,
            "best_conservative_return": best, "stop_reason": reason,
            "evidence_complete": evidence_complete,
            "primary_evidence_complete": primary_evidence_complete,
            "estimate_semantics": "unprofiled workload profiles rank experiments; they are not hard opportunity vetoes; candidate acceptance requires paired comparison",
            "decision_state": decision_state,
            "max_profile_overhead": max_profile_overhead,
            "conservative_fraction": conservative_fraction,
            "ranking_only": True}


def research_profile(spec, reference):
    """Build a prompt-sized inventory from library code, excluding its tests."""
    code_hotspots = [row for row in reference.get("hotspots", [])
                     if is_library_source(spec, row.get("path") or row.get("source_path"))]
    code_allocations = [row for row in reference.get("allocation_sites", [])
                        if is_library_source(spec, row.get("path"))]
    inventory = rank_hotspots({"hotspots": code_hotspots,
                               "allocation_sites": code_allocations})
    return {
        "source_hash": spec.source_hash,
        "configuration_hash": getattr(spec, "configuration_hash", None),
        "workload_hash": getattr(spec, "workload_hash", None),
        "package": spec.package,
        "baseline_passed": reference["passed"],
        "profiled_test_run_passed": reference.get("profiled_test_run_passed", reference["passed"]),
        "profiled_test_run_output": reference.get("profiled_test_run_output"),
        "baseline_evidence": {
            "authoritative_unprofiled_suite_passed": reference["passed"],
            "instrumented_profile_suite_passed": reference.get(
                "profiled_test_run_passed", reference["passed"]),
            "instrumented_run_is_diagnostic_only": True,
            "instrumented_returncode": reference.get("profiled_test_run_exit"),
            "instrumented_failure_output": reference.get("profiled_test_run_output"),
        },
        "pytest_exit": reference["pytest_exit"],
        "hotspot_count": len(code_hotspots),
        "allocation_site_count": len(code_allocations),
        "best_suite_profile_hint": inventory["best_suite_profile_hint"],
        "stop": False,
        "stop_reason": "frozen public workload attribution has not been collected yet",
        "hotspots": inventory["opportunities"],
        "allocation_sites": inventory["allocation_sites"],
        "inventory_truncated": False,
        "test_profiles": reference.get("test_profiles") or [],
        "import_profile": reference.get("import_profile"),
        "profiler_conflicts": reference.get("profiler_conflicts") or [],
        **{key: reference.get(key) for key in (
            "profile_scope", "python", "profiler_limits", "profile_evidence_version",
            "profile_total_seconds") if reference.get(key) is not None},
    }


SEARCH_IMPROVEMENT = 0.01
SUBSTANTIAL_SECONDS_PER_CALL = 1e-5
DISCOVERY_SCHEMA = "discovery-v2"
WRITER_COVERAGE = 0.90
WRITER_MAX_FILES = 8
CALL_OVERHEAD_FLOOR_SECONDS = 2e-6
TEST_BREADTH_LIMIT = 0.5
TEST_NODE_ID_CAP = 20
_GOOD_TAGS = ("tight_loop", "scanning_or_parsing", "numerical", "collection_traversal",
              "substantial_work_per_call", "native_dispatch")
_LOWER_TAGS = ("io", "thin_wrapper", "callback_heavy", "python_object_conversion", "already_native")
_RESTRICTIONS = {
    "io": "keep I/O on the Python path",
    "thin_wrapper": "the callee holds the time",
    "callback_heavy": "keep callbacks in Python",
    "python_object_conversion": "do not spend the boundary on object construction",
    "already_native": "do not reimplement the native library",
}
_NATIVE_MODULES = {"re", "regex", "json", "hashlib", "hmac", "zlib", "binascii", "struct",
                   "math", "cmath", "decimal", "numpy", "array", "mmap", "unicodedata"}
_IO_MODULES = {"os", "io", "pathlib", "socket", "logging", "subprocess", "shutil",
               "requests", "urllib", "http", "ftplib", "smtplib", "selectors"}
_IO_FUNCS = {"open", "print", "input"}
_IO_ATTRS = {"read", "write", "readline", "readlines", "writelines"}
_STRING_ATTRS = {"startswith", "endswith", "find", "rfind", "index", "rindex", "split",
                 "join", "strip", "lstrip", "rstrip", "match", "search", "fullmatch"}
_COLLECTION_ATTRS = {"items", "values", "keys"}
_COLLECTION_FUNCS = {"list", "dict", "set", "tuple", "iter"}
_CONVERSIONS = {"str", "list", "dict", "tuple", "set", "bytes", "bytearray", "object", "int", "float"}
_LOOP_NODES = (ast.For, ast.While, ast.AsyncFor, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _library_path(spec, path):
    """Return whether a profile path belongs to the pinned library."""
    return is_library_source(spec, path)


def _call_root(func):
    if isinstance(func, ast.Name):
        return func.id, None
    if isinstance(func, ast.Attribute):
        root = func.value
        while isinstance(root, ast.Attribute):
            root = root.value
        if isinstance(root, ast.Name):
            return root.id, func.attr
        return None, func.attr
    return None, None


def _is_docstring(statement):
    return (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant) and
            isinstance(statement.value.value, str))


def _single_call_body(body):
    statements = [statement for statement in body if not _is_docstring(statement)]
    if len(statements) != 1:
        return False
    statement = statements[0]
    value = statement.value if isinstance(statement, (ast.Return, ast.Expr, ast.Assign)) else None
    return isinstance(value, ast.Call)


def _comprehension_is_single_call(node):
    if isinstance(node, ast.DictComp):
        return isinstance(node.value, ast.Call) and isinstance(node.key, ast.Call)
    return isinstance(getattr(node, "elt", None), ast.Call)


def _module_bindings(tree):
    bindings = {}

    def visit(node, allow_import):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        if isinstance(node, ast.Import) and allow_import:
            for alias in node.names:
                bindings[alias.asname or alias.name.split(".", 1)[0]] = alias.name
        elif isinstance(node, ast.ImportFrom) and allow_import:
            module = node.module or ""
            for alias in node.names:
                if alias.name == "*":
                    continue
                bindings[alias.asname or alias.name] = f"{module}.{alias.name}".lstrip(".")
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    bindings.pop(target.id, None)
        for child in ast.iter_child_nodes(node):
            visit(child, allow_import and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)))

    visit(tree, True)
    return bindings


def _apply_import(bindings, node):
    if isinstance(node, ast.Import):
        for alias in node.names:
            bindings[alias.asname or alias.name.split(".", 1)[0]] = alias.name
    elif isinstance(node, ast.ImportFrom):
        module = node.module or ""
        for alias in node.names:
            if alias.name == "*":
                continue
            bindings[alias.asname or alias.name] = f"{module}.{alias.name}".lstrip(".")


def _shadow(bindings, node):
    if isinstance(node, ast.Name) and isinstance(getattr(node, "ctx", None), ast.Store):
        bindings[node.id] = None
    elif isinstance(node, ast.arg):
        bindings[node.arg] = None


def _resolved_module(bindings, root):
    if not root:
        return None
    bound = bindings.get(root, root)
    return bound


def _is_native_module(module):
    if not module:
        return False
    top = module.split(".", 1)[0]
    return top in _NATIVE_MODULES or module in _NATIVE_MODULES


def _is_io_module(module):
    if not module:
        return False
    top = module.split(".", 1)[0]
    return top in _IO_MODULES or module in _IO_MODULES


def _loop_has_native_call(node, bindings):
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        root, _attr = _call_root(child.func)
        module = _resolved_module(bindings, root)
        if _is_native_module(module):
            return True
    return False


def _parameter_names(node):
    args = getattr(node, "args", None)
    if args is None:
        return set()
    names = {arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    if args.vararg:
        names.add(args.vararg.arg)
    if args.kwarg:
        names.add(args.kwarg.arg)
    return names


def _iter_tag_nodes(root):
    """Walk a function, including lambdas and comprehensions, excluding nested defs."""
    yield root
    for child in ast.iter_child_nodes(root):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        yield from _walk_excluding_nested_functions(child)


def _walk_excluding_nested_functions(node):
    yield node
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return
    for child in ast.iter_child_nodes(node):
        yield from _walk_excluding_nested_functions(child)


def _thin_shape(node):
    if isinstance(node, ast.Lambda):
        return isinstance(node.body, ast.Call)
    body = getattr(node, "body", None)
    if not isinstance(body, list):
        return False
    real_body = [statement for statement in body if not _is_docstring(statement)]
    return (len(real_body) == 1 and isinstance(real_body[0], ast.Return) and
            isinstance(real_body[0].value, ast.Call))


def _classify_function(node, *, exclusive, cumulative, calls, exclusive_ratio=None,
                       module_tree=None):
    """Tag one function from its AST and measured exclusive time."""
    found = set()
    if node is None:
        return [], ["pinned source function was not found"]
    bindings = _module_bindings(module_tree) if module_tree is not None else {}
    parameters = _parameter_names(node)
    for name in parameters:
        bindings[name] = None
    has_native_call = False
    native_in_loop = False
    for child in _iter_tag_nodes(node):
        if isinstance(child, (ast.Import, ast.ImportFrom)):
            _apply_import(bindings, child)
        elif isinstance(child, ast.Assign):
            for target in child.targets:
                _shadow(bindings, target)
        elif isinstance(child, ast.BinOp):
            found.add("numerical")
        elif isinstance(child, (ast.Subscript, ast.Slice)):
            found.add("scanning_or_parsing")
        elif isinstance(child, ast.Call):
            root, attr = _call_root(child.func)
            module = _resolved_module(bindings, root)
            if _is_native_module(module) or (
                    attr in {"match", "search", "fullmatch"} and _is_native_module(module)):
                has_native_call = True
            if (module and module.split(".", 1)[0] in {"re", "regex"}) or attr in _STRING_ATTRS:
                found.add("scanning_or_parsing")
            if module and module.split(".", 1)[0] in {"math", "cmath"}:
                found.add("numerical")
            if root in _IO_FUNCS or _is_io_module(module) or attr in _IO_ATTRS:
                found.add("io")
            if isinstance(child.func, ast.Name) and child.func.id in parameters:
                found.add("callback_heavy")
    for child in _iter_tag_nodes(node):
        if not isinstance(child, _LOOP_NODES):
            continue
        if isinstance(child, (ast.For, ast.While, ast.AsyncFor)):
            body = child.body
            if not _single_call_body(body):
                found.add("tight_loop")
            iterator = getattr(child, "iter", None)
        else:
            if not _comprehension_is_single_call(child):
                found.add("tight_loop")
            iterator = child.generators[0].iter if child.generators else None
        if _loop_has_native_call(child, bindings):
            native_in_loop = True
        if iterator is None:
            continue
        if isinstance(iterator, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
            found.add("collection_traversal")
        elif isinstance(iterator, ast.Name):
            found.add("collection_traversal")
        elif isinstance(iterator, ast.Attribute) and iterator.attr in _COLLECTION_ATTRS:
            found.add("collection_traversal")
        elif isinstance(iterator, ast.Call):
            root, _attr = _call_root(iterator.func)
            module = _resolved_module(bindings, root)
            if root in _COLLECTION_FUNCS or (module and module.split(".", 1)[0] in _COLLECTION_FUNCS):
                found.add("collection_traversal")
        loop_conversions = 0
        loop_computation = 0
        for loop_child in ast.walk(child):
            if isinstance(loop_child, ast.BinOp) or isinstance(loop_child, (ast.Subscript, ast.Slice)):
                loop_computation += 1
            elif isinstance(loop_child, ast.Call):
                root, _attr = _call_root(loop_child.func)
                if root in _CONVERSIONS:
                    loop_conversions += 1
        if loop_conversions >= 2 and loop_conversions > loop_computation:
            found.add("python_object_conversion")
    per_call = exclusive / calls if calls else 0.0
    if calls and per_call >= SUBSTANTIAL_SECONDS_PER_CALL:
        found.add("substantial_work_per_call")
    if native_in_loop:
        found.add("native_dispatch")
    ratio = exclusive_ratio
    if ratio is None and cumulative > 0:
        ratio = exclusive / cumulative
    callee_holds_time = ratio is not None and ratio < 0.25 and "tight_loop" not in found
    if _thin_shape(node) or callee_holds_time:
        found.add("thin_wrapper")
    if (has_native_call and ratio is not None and ratio < 0.25 and
            "native_dispatch" not in found):
        found.add("already_native")
    tags = [tag for tag in (*_GOOD_TAGS, *_LOWER_TAGS) if tag in found]
    restrictions = [_RESTRICTIONS[tag] for tag in _LOWER_TAGS if tag in found]
    return tags, restrictions


def _module_name(spec, source_path):
    relative = Path(source_path)
    import_root = getattr(spec, "import_root", "") or ""
    if import_root not in {"", "."}:
        try:
            relative = relative.relative_to(import_root)
        except ValueError:
            pass
    parts = list(relative.with_suffix("").parts) if relative.suffix == ".py" else list(relative.parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _literal_string(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _relative_module(test_path, level, module, reference_root):
    package_parts = list(Path(test_path).parent.parts)
    if level:
        package_parts = package_parts[:max(0, len(package_parts) - (level - 1))] if level > 1 else package_parts
        if level >= 1:
            package_parts = list(Path(test_path).parent.parts)
            for _ in range(level):
                if package_parts:
                    package_parts.pop()
    names = [*package_parts, *(module.split(".") if module else [])]
    return ".".join(part for part in names if part not in {".", ""})


def _follow_reexport(reference_root, spec, module_name, symbol, seen=None):
    seen = set() if seen is None else seen
    if not module_name or (module_name, symbol) in seen:
        return False
    seen.add((module_name, symbol))
    relative = Path(*module_name.split("."))
    candidates = [reference_root / relative.with_suffix(".py"),
                  reference_root / relative / "__init__.py"]
    import_root = getattr(spec, "import_root", "") or ""
    if import_root not in {"", "."}:
        candidates.extend([Path(reference_root) / import_root / relative.with_suffix(".py"),
                           Path(reference_root) / import_root / relative / "__init__.py"])
    for path in candidates:
        source = pinned_source_file(spec, reference_root, path.relative_to(reference_root).as_posix()) if path.is_file() else None
        if source is None:
            continue
        tree = parse_source_cached(source)
        if tree is None:
            continue
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == symbol:
                return True
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == symbol:
                        return True
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    local = alias.asname or alias.name
                    if local != symbol and alias.name != "*":
                        continue
                    parent = node.module or ""
                    if node.level:
                        parent = _relative_module(path.relative_to(reference_root).as_posix(),
                                                  node.level, node.module, reference_root)
                    if alias.name == "*" or local == symbol:
                        if parent == module_name:
                            continue
                        if _follow_reexport(reference_root, spec, parent, alias.name if alias.name != "*" else symbol, seen):
                            return True
    return False


_PARSE_CACHE = {}


def parse_source_cached(path):
    from .source_identity import parse_source
    key = str(path)
    if key not in _PARSE_CACHE:
        _PARSE_CACHE[key] = parse_source(path)
    return _PARSE_CACHE[key]


def _static_test_match(spec, reference_root, test, source_path, function, qualname):
    path = reference_root / test
    source = pinned_source_file(spec, reference_root, test)
    if source is None:
        return None
    tree = parse_source_cached(source)
    if tree is None:
        return None
    module = _module_name(spec, source_path)
    short = function
    target_names = {short}
    if qualname:
        target_names.add(qualname.split(".")[-1])
    bindings = {}
    uncertain = False

    def bind_module(name, origin):
        bindings[name] = origin

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names):
            uncertain = True
        if isinstance(node, ast.Call):
            root, attr = _call_root(node.func)
            if attr == "importorskip" or (isinstance(node.func, ast.Name) and node.func.id == "importorskip"):
                if node.args and _literal_string(node.args[0]):
                    bind_module(_literal_string(node.args[0]).split(".")[-1], _literal_string(node.args[0]))
                elif node.args:
                    uncertain = True
            if root == "importlib" or (isinstance(node.func, ast.Attribute) and root == "importlib"):
                if not (node.args and _literal_string(node.args[0])):
                    uncertain = True
        if isinstance(node, ast.Name) and node.id == "exec":
            uncertain = True
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                bind_module(alias.asname or alias.name.split(".", 1)[0], alias.name)
        elif isinstance(node, ast.ImportFrom):
            origin = node.module or ""
            if node.level:
                origin = _relative_module(test, node.level, node.module, reference_root)
            for alias in node.names:
                if alias.name == "*":
                    uncertain = True
                    continue
                local = alias.asname or alias.name
                bind_module(local, f"{origin}.{alias.name}".lstrip("."))
                if alias.name in target_names or local in target_names:
                    imported_module = origin
                    if imported_module == module or imported_module.startswith(module + "."):
                        return True
                    if _follow_reexport(reference_root, spec, origin, alias.name):
                        return True
    text_modules = {value for value in bindings.values() if isinstance(value, str)}
    if module and any(value == module or value.startswith(module + ".") or
                      module.startswith(value + ".") for value in text_modules):
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in target_names:
                return True
            if isinstance(node, ast.Attribute) and node.attr in target_names:
                return True
    if uncertain:
        return None
    return False


def _dynamic_test_attribution(profile, identity, spec):
    rows = profile.get("test_profiles") or []
    if not rows:
        return None
    call_files = set()
    fixture_files = set()
    node_ids = []
    for item in rows:
        phase = item.get("phase")
        file_name = item.get("file")
        node_id = item.get("node_id")
        hit = False
        for row in item.get("hotspots") or []:
            path = row.get("path") or row.get("source_path")
            if path != identity.path:
                continue
            if row.get("function") == identity.name or row.get("qualname") == identity.qualname:
                hit = True
                break
            if (isinstance(row.get("line"), int) and identity.lineno <= row["line"] <= identity.lineno):
                hit = True
                break
        if not hit:
            continue
        if phase == "call":
            if file_name:
                call_files.add(file_name)
            if node_id:
                node_ids.append(node_id)
        else:
            if file_name:
                fixture_files.add(file_name)
    if not call_files:
        if fixture_files:
            return {"fixture_only": True}
        return None
    tests = sorted(call_files)
    configured = [test for test in (getattr(spec, "tests", None) or []) if isinstance(test, str)]
    unspecific = False
    if configured and len(tests) / max(len(configured), 1) > TEST_BREADTH_LIMIT:
        tests = list(configured)
        unspecific = True
    unique_ids = sorted(set(node_ids))
    digest = hashlib.sha256("\n".join(unique_ids).encode()).hexdigest()
    return {
        "tests": tests if not unspecific else list(configured),
        "tests_unspecific": unspecific,
        "test_node_ids": unique_ids[:TEST_NODE_ID_CAP],
        "test_node_id_count": len(unique_ids),
        "test_node_ids_sha256": digest,
        "fixture_only": False,
    }


def _relevant_tests(spec, reference_root, source_path, function, *, qualname=None,
                    identity=None, profile=None):
    tests = [test for test in (getattr(spec, "tests", None) or []) if isinstance(test, str)]
    if identity is not None and profile is not None:
        dynamic = _dynamic_test_attribution(profile, identity, spec)
        if dynamic and not dynamic.get("fixture_only"):
            return (dynamic["tests"], dynamic["tests_unspecific"], dynamic)
        if dynamic and dynamic.get("fixture_only"):
            pass
    matches = []
    uncertain = False
    for test in tests:
        result = _static_test_match(spec, reference_root, test, source_path, function, qualname)
        if result is True:
            matches.append(test)
        elif result is None:
            uncertain = True
    if matches and not uncertain:
        return matches, False, None
    return tests, True, None


def _parse_measurement(row):
    if "self_seconds" not in row:
        return None
    try:
        exclusive = float(row.get("self_seconds"))
        cumulative = float(row.get("cumulative_seconds", 0) or 0)
        calls = int(row.get("calls", 0) or 0)
    except (TypeError, ValueError):
        return None
    if exclusive < 0 or cumulative < 0 or calls < 0:
        return None
    if not math.isfinite(exclusive) or not math.isfinite(cumulative):
        return None
    return exclusive, cumulative, calls


def _blank_measurement():
    return {"exclusive_seconds": 0.0, "cumulative_seconds": 0.0, "calls": 0,
            "profile_fraction": 0.0, "exclusive_per_call": None, "sample_lines": []}


def _profile_total(container, hotspots):
    total = (container or {}).get("profile_total_seconds") if isinstance(container, dict) else None
    if isinstance(total, (int, float)) and math.isfinite(total) and total >= 0:
        return float(total)
    parts = []
    for row in sorted_frames(hotspots):
        parsed = _parse_measurement(row)
        if parsed:
            parts.append(parsed[0])
    return fsum_seconds(parts)


def _wall_seconds(row):
    samples = row.get("samples_ns") or []
    if not samples:
        return None
    try:
        values = [float(item) for item in samples]
    except (TypeError, ValueError):
        return None
    if any(not math.isfinite(value) or value <= 0 for value in values):
        return None
    return statistics.median(values) / 1_000_000_000


def _weighted_mean(pairs):
    if not pairs:
        return 0.0
    return fsum_seconds(share * weight for share, weight in pairs) / fsum_seconds(weight for _share, weight in pairs)


def _measurement_record(exclusive, cumulative, calls, library_total, profile_total, sample_lines):
    share = (exclusive / library_total) if library_total else 0.0
    fraction = (exclusive / profile_total) if profile_total else 0.0
    per_call = (exclusive / calls) if calls else None
    return {"exclusive_seconds": exclusive, "cumulative_seconds": cumulative, "calls": calls,
            "exclusive_share": share, "profile_fraction": fraction,
            "exclusive_per_call": per_call, "sample_lines": sorted(sample_lines)}


def _exclusive_ratio(named_exclusive, named_cumulative, contributors):
    contrib_exclusive = fsum_seconds(item.get("exclusive_seconds", 0.0) for item in
                                     sorted(contributors, key=lambda row: (
                                         row.get("path") or "", row.get("line") or 0, row.get("kind") or "")))
    numerator = named_exclusive + contrib_exclusive
    denom = max([named_cumulative, numerator,
                 *[item.get("cumulative_seconds", 0.0) for item in contributors]], default=0.0)
    if denom <= 0:
        return None
    return min(1.0, numerator / denom)


def _select_ratio_profile(suite, workload_rows, manifest):
    primary = [row for row in workload_rows if row.get("role") == "primary" and row["exclusive_seconds"] > 0]
    if primary:
        chosen = max(primary, key=lambda row: (row["exclusive_seconds"],
                                               -manifest.index(row["id"]) if row["id"] in manifest else 0))
        return chosen, chosen.get("contributors") or []
    if suite["exclusive_seconds"] > 0:
        return suite, suite.get("contributors") or []
    regression = [row for row in workload_rows if row["exclusive_seconds"] > 0]
    if regression:
        return regression[0], regression[0].get("contributors") or []
    return suite, suite.get("contributors") or []


def discover_candidates(spec, profile, manifest, reference_root):
    """Rank profiled library functions by exclusive CPU and group them by file.

    The result is a discovery plan. It records measurements, suitability, and
    tests. It does not predict a speedup or a native-call count.
    """
    reference_root = Path(reference_root)
    workloads = list(manifest.get("workloads", []))
    workload_by_id = {item["id"]: item for item in workloads}
    attribution_rows = {row.get("id"): row for row in
                        (profile.get("workload_attribution") or {}).get("results", [])}
    missing = [item["id"] for item in workloads
               if item.get("role") == "primary" and
               not isinstance((attribution_rows.get(item["id"]) or {}).get("profile"), dict)]
    if missing:
        shown = ", ".join(missing[:8])
        return {"schema": DISCOVERY_SCHEMA, "decision_state": "blocked",
                "summary": "deterministic discovery", "opportunities": [], "tasks": [],
                "omitted": [], "stop_reason": "",
                "blocker": {"stage": "discovery", "code": "workload-profile-missing",
                            "reason": f"primary workload profile is missing: {shown}",
                            "remedy": "profile the selected workloads before discovery"}}

    indexes = {}
    diagnostics = []
    identities = {}

    def identity_bucket(identity):
        key = identity_id(identity)
        return identities.setdefault(key, {
            "identity": identity, "suite": _blank_measurement(),
            "workloads": {}, "contributors": {}, "sample_lines": []})

    def add_diagnostic(code, **fields):
        diagnostics.append({"code": code, **fields})

    def attribute_rows(hotspots, *, profile_name, target):
        resolved_parts = []
        unresolved_parts = []
        native_parts = []
        for row in sorted_frames(hotspots):
            parsed = _parse_measurement(row)
            path = row.get("source_path") or row.get("path")
            function = row.get("function")
            line = row.get("line")
            if parsed is None:
                add_diagnostic("invalid_measurement", profile=profile_name, path=path,
                               line=line, function=function)
                continue
            exclusive, cumulative, calls = parsed
            if not isinstance(function, str):
                add_diagnostic("invalid_measurement", profile=profile_name, path=path,
                               line=line, function=function)
                unresolved_parts.append(exclusive)
                continue
            if path and not isinstance(path, str):
                add_diagnostic("unsafe_path", profile=profile_name, path=path,
                               line=line, function=function)
                unresolved_parts.append(exclusive)
                continue
            if not path:
                if exclusive > 0:
                    add_diagnostic("native_only", profile=profile_name, line=line,
                                   function=function)
                    native_parts.append(exclusive)
                continue
            mapped = path
            if not is_library_source(spec, mapped):
                continue
            if pinned_source_file(spec, reference_root, mapped) is None:
                add_diagnostic("unsafe_path", profile=profile_name, path=mapped,
                               line=line, function=function)
                unresolved_parts.append(exclusive)
                continue
            if not mapped.endswith(".py"):
                if exclusive > 0:
                    add_diagnostic("native_only", profile=profile_name, path=mapped,
                                   line=line, function=function)
                    native_parts.append(exclusive)
                continue
            index = load_index(indexes, spec, reference_root, mapped)
            if index is None:
                add_diagnostic("unmapped_generated" if exclusive > 0 else "unresolved_source",
                               profile=profile_name, path=mapped, line=line, function=function)
                unresolved_parts.append(exclusive)
                continue
            matched = match_frame(index, function, line if isinstance(line, int) else -1, path=mapped)
            if matched.diagnostic:
                add_diagnostic(matched.diagnostic["code"], profile=profile_name,
                               exclusive_seconds=exclusive, **{
                                   key: value for key, value in matched.diagnostic.items() if key != "code"})
                unresolved_parts.append(exclusive)
                continue
            identity = matched.identity
            if identity is None:
                add_diagnostic("unresolved_source", profile=profile_name, path=mapped,
                               line=line, function=function)
                unresolved_parts.append(exclusive)
                continue
            bucket = identity_bucket(identity)
            if matched.contributor:
                contrib_key = (matched.contributor["path"], matched.contributor["line"],
                               matched.contributor["kind"])
                contributor = bucket["contributors"].setdefault(contrib_key, {
                    **matched.contributor, "suite": _blank_measurement(), "workloads": {}})
                slot = contributor["suite"] if profile_name == "suite" else contributor["workloads"].setdefault(
                    profile_name, _blank_measurement())
                slot["exclusive_seconds"] = fsum_seconds([slot["exclusive_seconds"], exclusive])
                slot["cumulative_seconds"] = max(slot["cumulative_seconds"], cumulative)
                slot["calls"] += calls
            else:
                slot = bucket["suite"] if profile_name == "suite" else bucket["workloads"].setdefault(
                    profile_name, _blank_measurement())
                slot["exclusive_seconds"] = fsum_seconds([slot["exclusive_seconds"], exclusive])
                slot["cumulative_seconds"] = max(slot["cumulative_seconds"], cumulative)
                slot["calls"] += calls
            if isinstance(line, int) and line != identity.lineno:
                bucket["sample_lines"].append(line)
            resolved_parts.append(exclusive)
            target.append(exclusive)
        return {
            "resolved": fsum_seconds(resolved_parts),
            "unresolved": fsum_seconds(unresolved_parts),
            "native": fsum_seconds(native_parts),
        }

    suite_hotspots = profile.get("hotspots") or []
    suite_total = _profile_total(profile, suite_hotspots)
    suite_resolved_parts = []
    suite_attribution = attribute_rows(suite_hotspots, profile_name="suite", target=suite_resolved_parts)
    suite_library = suite_attribution["resolved"]
    suite_upper = fsum_seconds([suite_attribution["resolved"], suite_attribution["unresolved"]])
    suite_fraction = (suite_library / suite_total) if suite_total else 0.0
    suite_fraction_upper = (suite_upper / suite_total) if suite_total else 0.0

    workload_stats = {}
    undefined_primary = []
    for item in workloads:
        row = attribution_rows.get(item["id"]) or {}
        diagnostic = row.get("profile") or {}
        hotspots = diagnostic.get("hotspots") or []
        total = _profile_total(diagnostic, hotspots)
        resolved_parts = []
        attribution = attribute_rows(hotspots, profile_name=item["id"], target=resolved_parts)
        library = attribution["resolved"]
        upper = fsum_seconds([attribution["resolved"], attribution["unresolved"]])
        wall = _wall_seconds(row)
        if item.get("role") == "primary" and library <= 0:
            undefined_primary.append(item["id"])
        workload_stats[item["id"]] = {
            "role": item.get("role") or row.get("role"),
            "library": library, "upper": upper, "total": total, "wall": wall,
            "fraction": (library / total) if total else 0.0,
            "fraction_upper": (upper / total) if total else 0.0,
        }

    if undefined_primary:
        add_diagnostic("undefined_primary_share", workloads=undefined_primary)

    for item in (profile.get("profiler_conflicts") or []):
        add_diagnostic("profiler_conflict", **item)

    omitted = []
    candidates = []
    manifest_ids = [item["id"] for item in workloads]
    trees = {}

    def module_tree_for(path):
        if path not in trees:
            source = pinned_source_file(spec, reference_root, path)
            trees[path] = parse_source_cached(source) if source is not None else None
        return trees[path]

    unresolved_positive = any(
        item.get("code") in {"unresolved_source", "invalid_measurement", "unsafe_path",
                             "ambiguous_anonymous_region", "unmapped_generated", "native_only"}
        for item in diagnostics)

    for key, bucket in identities.items():
        identity = bucket["identity"]
        suite = bucket["suite"]
        suite_contrib = [item["suite"] | {"path": item["path"], "line": item["line"], "kind": item["kind"]}
                         for item in bucket["contributors"].values()]
        suite_attributed = fsum_seconds(
            [suite["exclusive_seconds"], *[item["exclusive_seconds"] for item in suite_contrib]])
        suite_record = _measurement_record(
            suite_attributed, max([suite["cumulative_seconds"],
                                   *[item["cumulative_seconds"] for item in suite_contrib]], default=0.0),
            suite["calls"], suite_library, suite_total, suite.get("sample_lines", []))
        suite_record["contributors"] = [
            {"kind": item["kind"], "path": item["path"], "line": item["line"],
             "exclusive_seconds": item["exclusive_seconds"],
             "cumulative_seconds": item["cumulative_seconds"], "calls": item["calls"]}
            for item in sorted(suite_contrib, key=lambda row: (row["path"], row["line"], row["kind"]))]
        workload_rows = []
        for item in workloads:
            measured = bucket["workloads"].get(item["id"], _blank_measurement())
            contribs = []
            for slot in bucket["contributors"].values():
                part = slot["workloads"].get(item["id"])
                if part is None:
                    continue
                contribs.append({"kind": slot["kind"], "path": slot["path"], "line": slot["line"],
                                 "exclusive_seconds": part["exclusive_seconds"],
                                 "cumulative_seconds": part["cumulative_seconds"],
                                 "calls": part["calls"]})
            attributed = fsum_seconds(
                [measured["exclusive_seconds"], *[part["exclusive_seconds"] for part in contribs]])
            stats = workload_stats[item["id"]]
            record = _measurement_record(
                attributed, max([measured["cumulative_seconds"],
                                 *[part["cumulative_seconds"] for part in contribs]], default=0.0),
                measured["calls"], stats["library"], stats["total"], measured.get("sample_lines", []))
            record.update({"id": item["id"], "role": stats["role"], "contributors": contribs})
            workload_rows.append(record)

        primary_pairs = []
        regression_pairs = []
        for record, item in zip(workload_rows, workloads):
            stats = workload_stats[item["id"]]
            if stats["wall"] is None or stats["wall"] <= 0:
                continue
            if stats["role"] == "primary":
                if stats["library"] <= 0:
                    continue
                primary_pairs.append((record["exclusive_share"], stats["wall"]))
            elif stats["role"] == "regression":
                if stats["library"] <= 0:
                    continue
                regression_pairs.append((record["exclusive_share"], stats["wall"]))
        primary_share = _weighted_mean(primary_pairs)
        regression_share = _weighted_mean(regression_pairs)
        suite_share = suite_record["exclusive_share"]
        attributed_any = (suite_record["exclusive_seconds"] > 0 or
                          any(row["exclusive_seconds"] > 0 for row in workload_rows))
        if not attributed_any:
            omitted.append({"file": identity.path, "line": identity.lineno,
                            "function": identity.name, "qualname": identity.qualname,
                            "reason": "zero_exclusive_time"})
            continue
        ratio_source, ratio_contribs = _select_ratio_profile(
            suite_record, workload_rows, manifest_ids)
        ratio = _exclusive_ratio(ratio_source["exclusive_seconds"] - fsum_seconds(
            item.get("exclusive_seconds", 0.0) for item in ratio_contribs),
            ratio_source["cumulative_seconds"], ratio_contribs)
        tags, restrictions = _classify_function(
            identity.node, exclusive=ratio_source["exclusive_seconds"],
            cumulative=ratio_source["cumulative_seconds"], calls=ratio_source["calls"],
            exclusive_ratio=ratio, module_tree=module_tree_for(identity.path))
        primary_per_call_pairs = []
        for record, item in zip(workload_rows, workloads):
            stats = workload_stats[item["id"]]
            if stats["role"] != "primary" or stats["wall"] is None or stats["wall"] <= 0:
                continue
            if record["exclusive_per_call"] is None:
                continue
            primary_per_call_pairs.append((record["exclusive_per_call"], stats["wall"]))
        primary_exclusive_per_call = _weighted_mean(primary_per_call_pairs) if primary_per_call_pairs else None
        if (primary_exclusive_per_call is not None and
                primary_exclusive_per_call < CALL_OVERHEAD_FLOOR_SECONDS and
                "call_overhead_risk" not in tags):
            tags = [*tags, "call_overhead_risk"]
        tests, unspecific, dynamic = _relevant_tests(
            spec, reference_root, identity.path, identity.name, qualname=identity.qualname,
            identity=identity, profile=profile)
        contributors = []
        seen = set()
        for slot in sorted(bucket["contributors"].values(),
                           key=lambda item: (item["path"], item["line"], item["kind"])):
            marker = (slot["path"], slot["line"], slot["kind"])
            if marker in seen:
                continue
            seen.add(marker)
            per_profile = {"suite": {
                "exclusive_seconds": slot["suite"]["exclusive_seconds"],
                "cumulative_seconds": slot["suite"]["cumulative_seconds"],
                "calls": slot["suite"]["calls"]}}
            for workload_id, part in slot["workloads"].items():
                per_profile[workload_id] = {
                    "exclusive_seconds": part["exclusive_seconds"],
                    "cumulative_seconds": part["cumulative_seconds"],
                    "calls": part["calls"]}
            contributors.append({"kind": slot["kind"], "path": slot["path"], "line": slot["line"],
                                 **per_profile})
        opportunity = {
            "id": key, "file": identity.path, "line": identity.lineno,
            "function": identity.name, "qualname": identity.qualname, "module": identity.path,
            "exclusive_seconds": suite_record["exclusive_seconds"],
            "cumulative_seconds": suite_record["cumulative_seconds"],
            "calls": suite_record["calls"],
            "primary_share": primary_share, "regression_share": regression_share,
            "suite_share": suite_share,
            "suite": {field: suite_record[field] for field in (
                "exclusive_seconds", "cumulative_seconds", "calls", "exclusive_share",
                "profile_fraction", "exclusive_per_call")},
            "workloads": [{field: row[field] for field in (
                "id", "role", "exclusive_seconds", "cumulative_seconds", "calls",
                "exclusive_share", "profile_fraction", "exclusive_per_call") if field in row}
                          for row in workload_rows],
            "suitability": tags, "restrictions": restrictions, "tests": tests,
            "tests_unspecific": unspecific,
            "profile_sample_lines": sorted(set(bucket["sample_lines"])),
            "contributors": contributors,
        }
        if dynamic:
            opportunity["test_node_ids"] = dynamic.get("test_node_ids")
            opportunity["test_node_id_count"] = dynamic.get("test_node_id_count")
            opportunity["test_node_ids_sha256"] = dynamic.get("test_node_ids_sha256")
        candidates.append(opportunity)

    candidates.sort(key=lambda row: (-row["primary_share"], -row["regression_share"],
                                     -row["suite_share"], row["file"], row["qualname"],
                                     row["line"]))
    omitted.sort(key=lambda row: (row["file"], row.get("qualname") or row["function"], row["line"]))

    primary_stats = [workload_stats[item["id"]] for item in workloads if item.get("role") == "primary"]
    primary_library = fsum_seconds(stat["library"] for stat in primary_stats)
    primary_upper_pairs = [(stat["fraction_upper"], stat["wall"]) for stat in primary_stats
                           if stat["wall"] is not None and stat["wall"] > 0]
    primary_upper = _weighted_mean(primary_upper_pairs) if primary_upper_pairs else None
    library_fraction = {
        "suite": suite_fraction,
        **{item["id"]: workload_stats[item["id"]]["fraction"] for item in workloads},
    }
    library_fraction_upper = {
        "suite": suite_fraction_upper,
        **{item["id"]: workload_stats[item["id"]]["fraction_upper"] for item in workloads},
    }

    has_resolved_positive = any(row["primary_share"] > 0 or row["regression_share"] > 0
                                or row["suite_share"] > 0 or row["suite"]["exclusive_seconds"] > 0
                                or any(item["exclusive_seconds"] > 0 for item in row["workloads"])
                                for row in candidates)
    decision_state = "actionable"
    stop_reason = ""
    blocker = None
    if not has_resolved_positive and unresolved_positive:
        decision_state = "blocked"
        blocker = {"stage": "discovery", "code": "unresolved-source-attribution",
                   "reason": "positive library time could not be attributed to source",
                   "remedy": "inspect attribution_diagnostics before discovery"}
    elif not has_resolved_positive:
        decision_state = "no-positive-library-cpu"
        stop_reason = "no positive source-backed library CPU was recorded"
    elif primary_library <= 0 and has_resolved_positive:
        decision_state = "no-primary-library-cpu"
        stop_reason = "no source-backed library CPU in the primary workloads"
    elif primary_upper is not None and primary_upper < SEARCH_IMPROVEMENT:
        decision_state = "library-share-below-search-gate"
        stop_reason = "library code is too small a share of primary workload time to clear the search gate"

    selected_ids = set()
    writer_coverage = {
        "target": WRITER_COVERAGE, "covered": 0.0, "covered_profile_fraction": 0.0,
        "file_count": 0, "max_files": WRITER_MAX_FILES, "stopped_by": "exhausted",
    }
    if decision_state == "actionable":
        files = {}
        for row in candidates:
            files.setdefault(row["file"], []).append(row)
        file_order = sorted(files, key=lambda path: (
            -fsum_seconds(item["primary_share"] for item in files[path]),
            -fsum_seconds(item["regression_share"] for item in files[path]),
            -fsum_seconds(item["suite_share"] for item in files[path]),
            path))
        covered = 0.0
        selected_files = []
        has_primary = any(row["primary_share"] > 0 for row in candidates)
        for path in file_order:
            rows = files[path]
            primary_rows = [row for row in rows if row["primary_share"] > 0]
            if not primary_rows:
                for row in rows:
                    row["writer_selected"] = False
                    row["writer_defer_reason"] = "no_primary_share"
                continue
            if len(selected_files) >= WRITER_MAX_FILES:
                for row in rows:
                    if row["primary_share"] > 0:
                        row["writer_selected"] = False
                        row["writer_defer_reason"] = "beyond_writer_file_limit"
                    else:
                        row["writer_selected"] = False
                        row["writer_defer_reason"] = "no_primary_share"
                continue
            if selected_files and covered >= WRITER_COVERAGE:
                for row in rows:
                    if row["primary_share"] > 0:
                        row["writer_selected"] = False
                        row["writer_defer_reason"] = "beyond_writer_coverage"
                    else:
                        row["writer_selected"] = False
                        row["writer_defer_reason"] = "no_primary_share"
                continue
            selected_files.append(path)
            for row in rows:
                if row["primary_share"] > 0:
                    row["writer_selected"] = True
                    selected_ids.add(row["id"])
                    covered = fsum_seconds([covered, row["primary_share"]])
                else:
                    row["writer_selected"] = False
                    row["writer_defer_reason"] = "no_primary_share"
        if has_primary and not selected_files and file_order:
            path = file_order[0]
            selected_files.append(path)
            for row in files[path]:
                if row["primary_share"] > 0:
                    row["writer_selected"] = True
                    selected_ids.add(row["id"])
                    covered = fsum_seconds([covered, row["primary_share"]])
        for row in candidates:
            if "writer_selected" not in row:
                row["writer_selected"] = False
                row["writer_defer_reason"] = "no_primary_share"
        stopped_by = "exhausted"
        if covered >= WRITER_COVERAGE:
            stopped_by = "coverage"
        if len(selected_files) >= WRITER_MAX_FILES and covered < WRITER_COVERAGE:
            stopped_by = "max_files"
        if not file_order:
            stopped_by = "exhausted"
        selected_fraction_pairs = []
        for item in workloads:
            stats = workload_stats[item["id"]]
            if stats["role"] != "primary" or stats["wall"] is None or stats["wall"] <= 0 or not stats["total"]:
                continue
            selected_exclusive = fsum_seconds(
                next((row["exclusive_seconds"] for row in candidate["workloads"] if row["id"] == item["id"]), 0.0)
                for candidate in candidates if candidate.get("writer_selected"))
            selected_fraction_pairs.append((selected_exclusive / stats["total"], stats["wall"]))
        writer_coverage = {
            "target": WRITER_COVERAGE,
            "covered": covered,
            "covered_profile_fraction": _weighted_mean(selected_fraction_pairs) if selected_fraction_pairs else 0.0,
            "file_count": len(selected_files),
            "max_files": WRITER_MAX_FILES,
            "stopped_by": stopped_by,
        }
    else:
        for row in candidates:
            row["writer_selected"] = False
            row["writer_defer_reason"] = "no_primary_share" if row["primary_share"] <= 0 else "beyond_writer_coverage"

    grouped = {}
    for candidate in candidates:
        grouped.setdefault(candidate["file"], []).append(candidate)
    tasks = []
    for path, rows in grouped.items():
        tasks.append({"module": path, "file": path,
                      "primary_share": fsum_seconds(row["primary_share"] for row in rows),
                      "exclusive_seconds": fsum_seconds(row["suite"]["exclusive_seconds"] for row in rows),
                      "candidates": rows})
    tasks.sort(key=lambda task: (-task["primary_share"], -task["exclusive_seconds"], task["file"]))
    profile_hash = hashlib.sha256(json.dumps({
        "hotspots": profile.get("hotspots") or [],
        "workload_attribution": (profile.get("workload_attribution") or {}).get("results") or [],
        "test_profiles": profile.get("test_profiles") or [],
        "python": profile.get("python") or python_identity(),
    }, sort_keys=True, default=str).encode()).hexdigest()
    plan = {"schema": DISCOVERY_SCHEMA, "summary": "deterministic discovery",
            "controller_assigned": True, "decision_state": decision_state,
            "stop_reason": stop_reason, "tasks": tasks, "opportunities": candidates,
            "omitted": omitted, "attribution_diagnostics": diagnostics,
            "library_fraction": library_fraction,
            "library_fraction_upper": library_fraction_upper,
            "writer_coverage": writer_coverage,
            "profile_hash": profile_hash,
            "python": profile.get("python") or python_identity(),
            "constants": {"writer_coverage": WRITER_COVERAGE, "writer_max_files": WRITER_MAX_FILES,
                          "call_overhead_floor_seconds": CALL_OVERHEAD_FLOOR_SECONDS,
                          "test_breadth_limit": TEST_BREADTH_LIMIT,
                          "search_improvement": SEARCH_IMPROVEMENT}}
    if blocker:
        plan["blocker"] = blocker
    return plan


class ProjectProfiler:
    def __init__(self, spec, timeout=900, output_chars=100_000, extra_readable=()):
        self.spec = spec
        self.root = Path(spec.root)
        self.scratch = self.root / "runs/project-sandbox"
        self.timeout, self.output_chars = timeout, output_chars
        (self.root / "runs").mkdir(parents=True, exist_ok=True)
        python_root = self.root / spec.reference / spec.import_root
        readable = [self.root / spec.reference, self.root / spec.candidate,
                    self.root / "runs", ROOT / "harness", ROOT / ".venv"]
        readable.extend(Path(item) for item in extra_readable)
        if (getattr(spec, "environment_lock", None) or {}).get("schema_version") == 2:
            readable.extend(Path(item).parents[2] for item in extra_readable)
        self.sandbox = sandbox_for(self.root, readable, [], self.scratch)
        dependencies = self.scratch / "deps"
        self.sandbox.env["PYTHONPATH"] = f"{python_root}:{dependencies}:{ROOT}"
        self.dependencies = dependencies
        self.python = ROOT / ".venv/bin/python"
        self.dependency_report = None
        self.sandbox.preflight()

    def _install_test_dependencies(self):
        """Install only declared, wheel-published project requirements outside the jail.

        Resolution happens in the trusted controller before test execution. The
        worker still runs offline, and the controller's locked dependencies are
        into a scratch target so project versions cannot replace the controller stack.
        """
        candidates = [self.root / self.spec.reference / "tests/requirements.txt",
                      self.root / self.spec.reference / "test/requirements.txt"]
        requirements = next((path for path in candidates if path.is_file()), None)
        if getattr(self.spec, "contract", None) and not getattr(self.spec, "environment_lock", None):
            raise BuildBlocker("environment", "dependency-lock-missing",
                "project test dependencies have not been prepared",
                "run prepare with --resolve-dependencies before profiling")
        declared = list((getattr(self.spec, "contract", None) or {}).get("dependencies", {}).get("runtime", []))
        declared += list((getattr(self.spec, "contract", None) or {}).get("dependencies", {}).get("test", []))
        locked_contract = bool(getattr(self.spec, "contract", None) and
                               getattr(self.spec, "environment_lock", None))
        if requirements is None and not declared and not locked_contract:
            return None
        from packaging.requirements import Requirement
        for line_number, raw in enumerate(requirements.read_text().splitlines() if requirements else [], 1):
            line = raw.partition("#")[0].strip()
            if not line:
                continue
            if line.startswith("-") or " @ " in line or "://" in line:
                raise ValueError(f"unsupported test dependency entry at {requirements.name}:{line_number}")
            try:
                Requirement(line)
            except Exception as error:
                raise ValueError(f"invalid test dependency at {requirements.name}:{line_number}") from error
        shutil.rmtree(self.dependencies, ignore_errors=True)
        self.dependencies.mkdir(parents=True)
        report = self.scratch / "project-test-dependencies.json"
        from .project_build import _installer_python
        installer = _installer_python(controller_installer_root(), ROOT / ".venv/bin/python")
        self.python = installer
        lock = getattr(self.spec, "environment_lock", None)
        artifact_dir = self.root / "runs/controller/project-artifacts"
        if lock and getattr(self.spec, "contract", None):
            wheels = []
            for item in lock.get("artifacts", []):
                path = artifact_dir / item["filename"]
                if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
                    raise RuntimeError("locked project test artifact is missing or changed")
                wheels.append(str(path))
            argv = [str(installer), "-P", "-m", "pip", "install", "--disable-pip-version-check",
                    "--no-input", "--no-index", "--no-deps", "--no-compile", "--target",
                    str(self.dependencies), "--report", str(report), *wheels]
            result = subprocess.run(argv, cwd=self.root, env=clean_env(self.root),
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=self.timeout)
        else:
            # Historical records and unlocked offline profiling retain an explicit
            # resolver path. The private installer and target directory keep project
            # packages out of the controller interpreter and its locked dependencies.
            argv = [str(installer), "-P", "-m", "pip", "install",
                    "--disable-pip-version-check", "--no-input", "--only-binary=:all:",
                    "--no-compile", "--target", str(self.dependencies), "--report", str(report)]
            if requirements:
                argv += ["--requirement", str(requirements)]
            argv += declared
            result = subprocess.run(argv, cwd=self.root, env=clean_env(self.root),
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                    timeout=self.timeout)
        if result.returncode:
            detail = (result.stdout + result.stderr)[-3000:]
            raise RuntimeError("declared project test dependencies could not be installed "
                               "from binary distributions: " + detail)
        resolved = json.loads(report.read_text())
        manifest = {"requirements_sha256": hashlib.sha256(requirements.read_bytes()).hexdigest() if requirements else None,
                    "resolved": sorted({item["metadata"]["name"].lower():
                                        item["metadata"]["version"]
                                        for item in resolved.get("install", [])}.items()),
                    "report_sha256": hashlib.sha256(report.read_bytes()).hexdigest(),
                    "installer": "private-pip-wheel-only"}
        if lock:
            manifest["environment_lock_sha256"] = lock.get("sha256")
        self.dependency_report = manifest
        return manifest

    def baseline(self):
        if (getattr(self.spec, "contract", None) or {}).get("contract_version", 0) >= 3:
            return self._run("reference")
        if not self.spec.tests:
            raise ValueError("project has no discoverable tests; baseline is blocked until tests are supplied")
        manifest = self._install_test_dependencies()
        if manifest:
            dump(self.root / "runs/bundle/project-test-dependencies.json", manifest)
        return self._run("reference")

    def _run(self, tree):
        if (getattr(self.spec, "contract", None) or {}).get("contract_version", 0) >= 3:
            from .project_build import build_source_wheel
            from .project_tests import run_project_tests
            artifacts = self.root / "runs/controller/project-artifacts"
            wheel = build_source_wheel(self.root, self.spec.contract, artifacts, self.sandbox, tree=tree)
            baseline = run_project_tests(self.root, self.spec.contract, wheel, artifacts,
                                         self.sandbox, tree=tree, profile=False)
            report = run_project_tests(self.root, self.spec.contract, wheel, artifacts,
                                       self.sandbox, tree=tree, profile=True)
            report["profiled_test_run_passed"] = report["passed"]
            report["profiled_test_run_exit"] = report.get("pytest_exit", report.get("returncode"))
            if not report["passed"]:
                report["profiled_test_run_output"] = report.get("output", "")[-3000:]
            report["passed"] = baseline["passed"]
            report["pytest_exit"] = baseline.get("pytest_exit", 0 if baseline["passed"] else 1)
            report["baseline_test_run"] = {"passed": baseline["passed"],
                "returncode": baseline.get("returncode"), "count": baseline.get("count"),
                "executed": baseline.get("executed"), "output": baseline.get("output", "")[-3000:]}
            report.setdefault("hotspots", [])
            report.setdefault("allocation_sites", [])
            if not baseline["passed"]:
                report["blocker"] = baseline.get("blocker")
                report["pytest_exit"] = baseline.get("pytest_exit", 1)
            elif not report["hotspots"] and not report["allocation_sites"]:
                report["passed"] = False
                report["blocker"] = {"stage": "profile", "code": "profile-evidence-empty",
                    "reason": "instrumented profile produced no hotspot or allocation evidence",
                    "remedy": "inspect the profile runner and selected test workload"}
            report.setdefault("pytest_exit", 0 if report["passed"] else 1)
            report["profile_hash"] = hashlib.sha256(json.dumps({"hotspots": report.get("hotspots", []),
                "allocation_sites": report.get("allocation_sites", [])}, sort_keys=True).encode()).hexdigest()
            report.update(profile_metadata("suite"))
            self.dependency_report = {"environment_lock_sha256": (self.spec.environment_lock or {}).get("sha256")}
            return report
        python = getattr(self, "python", ROOT / ".venv/bin/python")
        source_root = self.root / tree
        run_root = self.scratch / "projects" / tree
        if run_root.is_symlink():
            raise PermissionError("profile working tree cannot be a symlink")
        shutil.rmtree(run_root, ignore_errors=True)
        run_root.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source_root, run_root)
        package_root = run_root / self.spec.import_root
        self.sandbox.env["PYTHONPATH"] = f"{package_root}:{self.scratch / 'deps'}:{ROOT}"
        if not any((run_root / name).is_file()
                   for name in ("pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg")):
            (run_root / "pytest.ini").write_text("[pytest]\n")
        command = [str(python), "-P", "-m", "harness.project_profile", "--project-root",
                   str(run_root), "--python-root", str(package_root),
                   "--cache-root", str(self.scratch / "pytest-cache"), *self.spec.tests]
        result = self.sandbox.run(command, cwd=run_root, timeout=self.timeout,
                                  output_limit=8_000_000,
                                  log=self.scratch / f"{tree}-profile.log")
        if result.returncode not in (0, 1, 2, 3, 4, 5) or result.timed_out or "[command killed:" in result.output:
            raise RuntimeError(f"{tree} profile worker failed: {result.output[-3000:]}")
        try:
            report = json.loads(result.output.splitlines()[-1])
        except (ValueError, IndexError) as error:
            raise RuntimeError(f"{tree} profile produced no evidence: {result.output[-3000:]}") from error
        report["passed"] = result.returncode == 0 and report["pytest_exit"] == 0
        report["profile_hash"] = hashlib.sha256(json.dumps(
            {"hotspots": report["hotspots"], "allocation_sites": report.get("allocation_sites", [])},
            sort_keys=True).encode()).hexdigest()
        report.update(profile_metadata("suite"))
        return report


def save_workloads(spec, manifest):
    value = validate_workloads(manifest)
    path = Path(spec.root) / "runs" / "bundle" / "frozen-workloads.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    dump(path, value)
    digest = workload_hash(value)
    dump(Path(spec.root) / "runs" / "bundle" / "frozen-workloads.lock.json", {"sha256": digest})
    return str(path), digest


def execute_workloads(spec, manifest, tree="reference", *, samples=9, package_root_override=None,
                      profile=False, timing_mode="final"):
    value = validate_workloads(manifest)
    if timing_mode not in {"smoke", "search", "final"}:
        raise ValueError("timing_mode must be smoke, search, or final")
    if type(samples) is not int or samples < 1 or samples > 9:
        raise ValueError("project process sample count must be between one and nine")
    path = Path(spec.root) / "runs" / "bundle" / "frozen-workloads.json"
    if not path.is_file() or _public_workload_hash(json.loads(path.read_text())) != _public_workload_hash(value):
        raise ValueError("workloads must be frozen before any candidate run")
    sandbox = ProjectProfiler(spec, extra_readable=(package_root_override,) if package_root_override else ())
    python = ROOT / ".venv/bin/python"
    results = []
    for item in value["workloads"]:
        single = {"schema_version": 1, "workloads": [item]}
        single_path = sandbox.scratch / f"{tree}-{item['id']}.json"
        dump(single_path, single)
        samples_ns, rss, observed, native_calls, benchmark_environments = [], [], None, [], []
        timing_batches, calibration_times, calibration_targets = [], [], []
        attribution = None
        for sample in range(samples):
            package_root = package_root_override or (Path(spec.root) / tree / spec.import_root)
            isolated = (getattr(spec, "environment_lock", None) or {}).get("schema_version") == 2
            if isolated:
                if package_root_override is None:
                    raise ValueError("locked project workloads require an installed reference or candidate wheel")
                python = Path(package_root).parents[2] / "bin/python"
                if not python.is_file():
                    raise ValueError("installed wheel execution environment is missing")
            command = [str(python), "-P", "-m", "harness.project_benchmark", "--package-root",
                       str(package_root), "--workload-file", str(single_path),
                       "--mode", timing_mode]
            if isolated:
                command = [str(python), "-I", str(ROOT / "harness/project_benchmark.py"),
                           "--package-root", str(package_root), "--workload-file", str(single_path),
                           "--mode", timing_mode]
            if tree == "reference":
                command.append("--reference-baseline")
            if profile and sample == 0:
                command.append("--profile")
            cwd = package_root_override or (Path(spec.root) / tree)
            extra_env = {"PORTLAB_NATIVE_EXTENSION_IMPORT_NAME":
                         spec.adapter.get("extension_import_name", "")}
            if isolated:
                from .project_build import project_env
                extra_env.update(project_env(python))
            elif package_root_override is not None:
                extra_env["PYTHONPATH"] = f"{package_root_override}:{ROOT}"
            result = sandbox.sandbox.run(command, cwd=cwd,
                timeout=sandbox.timeout, output_limit=sandbox.output_chars,
                log=sandbox.scratch / f"{tree}-{item['id']}-{sample}.log",
                extra_env=extra_env)
            if result.returncode:
                raise RuntimeError(f"{tree} workload {item['id']} failed: {result.output[-3000:]}")
            report = json.loads(result.output.splitlines()[-1])
            record = report["results"][0]
            benchmark_environments.append(report.get("benchmark_environment"))
            if record["result"].get("status") in {"fixture_error", "observation_error"}:
                raise ValueError(f"workload {item['id']} fixture or observer failed: {record['result']}")
            if observed is not None and observed != record["result"]:
                raise ValueError(f"workload result was unstable: {item['id']}")
            observed = record["result"]
            record_samples = record.get("samples_ns") or []
            if record_samples:
                samples_ns.append(int(statistics.median(record_samples)))
            elif timing_mode != "smoke":
                raise ValueError(f"{tree} timed workload {item['id']} returned no timing samples")
            peak_rss = record.get("peak_rss_bytes")
            if type(peak_rss) is not int or peak_rss < 0:
                raise ValueError(f"{tree} workload {item['id']} returned no valid RSS sample")
            rss.append(peak_rss)
            native_calls.append(record.get("native_timed_calls"))
            timing_batches.append(record.get("timing_batch_size", 1))
            calibration_times.append(record.get("timing_calibration_seconds", 0.0))
            calibration_targets.append(record.get("timing_target_met", False))
            if sample == 0:
                attribution = record.get("profile")
                if attribution is not None:
                    median_wall = statistics.median(record.get("samples_ns", [])) / 1_000_000_000
                    attribution["unprofiled_wall_median_seconds"] = median_wall
                    attribution["profile_overhead_ratio"] = (
                        attribution["profiled_wall_seconds"] / median_wall if median_wall > 0 else None)
                    attribution.update(profile_metadata("workload"))
                    for hotspot in attribution.get("hotspots", []):
                        hotspot["source_path"] = map_installed_path(spec, hotspot.get("path"))
        results.append({"id": item["id"], "role": item["role"], "result": observed,
                        "samples_ns": samples_ns[:samples], "peak_rss_bytes": int(statistics.median(rss)),
                        "peak_rss_samples": rss, "native_timed_calls": native_calls,
                        "benchmark_environments": benchmark_environments,
                        "timing_batch_sizes": timing_batches,
                        "timing_calibration_seconds": calibration_times,
                        "timing_target_met": all(calibration_targets),
                        **({"profile": attribution} if profile else {})})
    evidence = {"results": results}
    evidence["workloads"] = value
    evidence["workload_hash"] = workload_hash(value)
    return evidence


def execute_paired_workloads(spec, manifest, candidate_site, *,
                             samples=PROJECT_PAIRED_PROCESS_SAMPLES, reference_site=None,
                             mode="final"):
    """Collect fresh reference/candidate processes in alternating order."""
    expected_pairs = {"search": PROJECT_SEARCH_PROCESS_SAMPLES,
                      "final": PROJECT_PAIRED_PROCESS_SAMPLES}.get(mode)
    if expected_pairs is None or samples != expected_pairs:
        raise ValueError(f"{mode} project comparison requires exactly {expected_pairs} alternating process pairs")
    reference = {"workloads": validate_workloads(manifest), "results": []}
    candidate = {"workloads": validate_workloads(manifest), "results": []}
    ref_rows = {item["id"]: {"samples_ns": [], "peak_rss_samples": [], "native_timed_calls": [],
                             "benchmark_environments": [], "timing_batch_sizes": [], "timing_calibration_seconds": [],
                             "timing_target_met": []}
                for item in manifest["workloads"]}
    cand_rows = {item["id"]: {"samples_ns": [], "peak_rss_samples": [], "native_timed_calls": [],
                              "benchmark_environments": [], "timing_batch_sizes": [], "timing_calibration_seconds": [],
                              "timing_target_met": []}
                 for item in manifest["workloads"]}
    results_by_id = {item["id"]: {"reference": None, "candidate": None} for item in manifest["workloads"]}
    for sample_index in range(samples):
        if sample_index % 2 == 0:
            before = execute_workloads(spec, manifest, "reference", samples=1,
                                       package_root_override=reference_site, timing_mode=mode)
            after = execute_workloads(spec, manifest, "candidate", samples=1,
                                      package_root_override=candidate_site, timing_mode=mode)
        else:
            after = execute_workloads(spec, manifest, "candidate", samples=1,
                                      package_root_override=candidate_site, timing_mode=mode)
            before = execute_workloads(spec, manifest, "reference", samples=1,
                                       package_root_override=reference_site, timing_mode=mode)
        for row in before["results"]:
            target = ref_rows[row["id"]]
            target["samples_ns"].extend(row["samples_ns"])
            target["peak_rss_samples"].extend(row["peak_rss_samples"])
            target["native_timed_calls"].extend(row["native_timed_calls"])
            target["benchmark_environments"].extend(row.get("benchmark_environments", []))
            target["timing_batch_sizes"].extend(row["timing_batch_sizes"])
            target["timing_calibration_seconds"].extend(row["timing_calibration_seconds"])
            target["timing_target_met"].append(row["timing_target_met"])
            results_by_id[row["id"]]["reference"] = row["result"]
        for row in after["results"]:
            target = cand_rows[row["id"]]
            target["samples_ns"].extend(row["samples_ns"])
            target["peak_rss_samples"].extend(row["peak_rss_samples"])
            target["native_timed_calls"].extend(row["native_timed_calls"])
            target["benchmark_environments"].extend(row.get("benchmark_environments", []))
            target["timing_batch_sizes"].extend(row["timing_batch_sizes"])
            target["timing_calibration_seconds"].extend(row["timing_calibration_seconds"])
            target["timing_target_met"].append(row["timing_target_met"])
            results_by_id[row["id"]]["candidate"] = row["result"]
    for item in manifest["workloads"]:
        identifier = item["id"]
        for rows, values in ((reference["results"], ref_rows), (candidate["results"], cand_rows)):
            sample = values[identifier]
            result = results_by_id[identifier]["reference" if rows is reference["results"] else "candidate"]
            rss = sample["peak_rss_samples"]
            timing_batches = PROJECT_SEARCH_TIMING_BATCHES if mode == "search" else PROJECT_FINAL_TIMING_BATCHES
            rows.append({"id": identifier, "role": item["role"], "result": result,
                         "samples_ns": sample["samples_ns"], "peak_rss_bytes": int(statistics.median(rss)),
                         "peak_rss_samples": rss, "native_timed_calls": sample["native_timed_calls"],
                         "benchmark_environments": sample["benchmark_environments"],
                         "timing_batch_sizes": sample["timing_batch_sizes"],
                         "timing_calibration_seconds": sample["timing_calibration_seconds"],
                         "timing_target_met": all(sample["timing_target_met"]),
                         "timing_mode": mode, "timing_batches_per_process": timing_batches})
    for record in (reference, candidate):
        record["workload_hash"] = workload_hash(manifest)
    return reference, candidate
