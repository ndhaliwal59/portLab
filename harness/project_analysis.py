"""Source-independent profiling, workload validation, and acceptance gates."""
from __future__ import annotations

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
import subprocess
import sys
import tempfile
import time
from queue import Queue
from concurrent.futures import ThreadPoolExecutor

from .project_build import BuildBlocker, controller_installer_root
from .runtime import ROOT, clean_env, dump
from .sandbox import sandbox_for
from .source_identity import (
    identity_id, is_library_path, is_library_source, load_index,
    map_installed_path, match_frame, pinned_source_file, profile_metadata,
    python_identity, sorted_frames, fsum_seconds, source_classification,
)


WORKLOADS = {"schema_version": 1, "workloads": []}
_IMPORT = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$")
MAX_NATIVE_CALLS_PER_PUBLIC_CALL = 10_000
DISCOVERY_PROCESS_SAMPLES = 5
DISCOVERY_PY_SPY_REPETITIONS = 2
DISCOVERY_QUICK_CAPTURE_SECONDS = 0.5
DISCOVERY_QUICK_CAPTURE_WINDOWS = (DISCOVERY_QUICK_CAPTURE_SECONDS, 2.1, 8.1)
DISCOVERY_QUICK_CAPTURE_MIN_SAMPLES = 100
DISCOVERY_EXECUTION_VERSION = 7


def validate_workloads(value, *, require_primary=True):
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
            if isinstance(scenario, dict) and scenario.get("kind") == "operations":
                from .workload_operations import validate_operations
                validate_operations(scenario, module.split(".")[0])
                if args or kwargs:
                    raise ValueError("operation scenario inputs must be frozen in its steps")
            elif (not isinstance(scenario, dict) or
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
    if require_primary and not any(item["role"] == "primary" for item in clean):
        raise ValueError("at least one primary workload is required")
    return {"schema_version": 1, "workloads": clean}


def workload_hash(value, *, require_primary=True):
    return hashlib.sha256(json.dumps(validate_workloads(value, require_primary=require_primary), sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def _public_workload_hash(value, *, require_primary=True):
    """Hash public API inputs independently from candidate-native call expectations."""
    frozen = validate_workloads(value, require_primary=require_primary)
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


def paired_compare(reference, candidate, *, minimum_improvement=.05, max_regression=.05,
                   primary_workload_ids=None):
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
    primary_ids = {case["id"] for case in cases if case["role"] == "primary"}
    mix_ids = primary_ids if primary_workload_ids is None else set(primary_workload_ids)
    if not mix_ids or not mix_ids <= primary_ids:
        raise ValueError("aggregate must select a nonempty subset of frozen primary workloads")
    performance_cases = [case for case in cases if case["id"] in mix_ids]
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
    """Present the frozen broad mix alongside each explicitly supplied target.

    Historical comparisons containing ratios alone cannot recover a total
    runtime. Keep that absence explicit instead of averaging their speedups.
    """
    comparison = performance.get("comparison") or {}
    target_ids = performance.get("target_workload_ids")
    cases = {case["id"]: case for case in comparison.get("cases", [])}
    aliases = performance.get("target_aliases")
    if aliases is None:
        aliases = {identifier: identifier for identifier, case in cases.items()
                   if (case.get("role") == "primary" if target_ids is None else identifier in target_ids)}
    return {
        "overall": comparison.get("overall") or {"available": False,
            "reason": "Historical comparison has no aggregate timings; original reference/candidate samples are required."},
        "targeted_workloads": [{"id": alias, **{key: cases[identifier][key] for key in (
            "speedup", "speedup_ci95", "runtime_improvement", "reference_median_ns", "candidate_median_ns")
            if key in cases[identifier]}}
            for alias, identifier in aliases.items() if identifier in cases],
        "workload_hash": performance.get("workload_hash"),
        "candidate_wheel_sha256": performance.get("candidate_wheel_sha256"),
    }


def rank_hotspots(report):
    rows = report.get("hotspots", [])
    total_cpu = sum(max(0.0, row.get("self_seconds", row.get("cumulative_seconds", 0))) for row in rows)
    opportunities = []
    for row in rows:
        seconds = max(0.0, row.get("self_seconds", row.get("cumulative_seconds", 0)))
        share = min(1.0, max(0.0, seconds / total_cpu)) if total_cpu else 0
        opportunities.append({**row, "suite_profile_share": share})
    opportunities.sort(key=lambda row: (-row["suite_profile_share"],
                                        row["path"], row["line"], row["function"]))
    for index, row in enumerate(opportunities, 1):
        row["rank"] = index
    allocations = sorted(report.get("allocation_sites", []),
                         key=lambda row: (-row["bytes"], row["path"] or "", row["line"]))
    total_allocations = sum(row["bytes"] for row in allocations)
    for row in allocations:
        row["share"] = row["bytes"] / total_allocations if total_allocations else 0
    return {"opportunities": opportunities, "allocation_sites": allocations,
            "stop": False, "ranking_only": True}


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
        "stop": False,
        "stop_reason": "discovery task selection has not run yet",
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


TEST_BREADTH_LIMIT = 0.5
TEST_NODE_ID_CAP = 20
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
    from .project_tests import _import_tops, _staged_suite_path
    configured = [test for test in (getattr(spec, "tests", None) or []) if isinstance(test, str)]
    import_tops = _import_tops(getattr(spec, "contract", None) or {})
    source_by_staged_path = {_staged_suite_path(test, import_tops).as_posix(): test for test in configured}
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
        file_name = source_by_staged_path.get(file_name, file_name)
        if phase == "call":
            if file_name:
                call_files.add(file_name)
            if node_id:
                node_file, separator, case = node_id.partition("::")
                node_ids.append(source_by_staged_path.get(node_file, node_file) + separator + case)
        else:
            if file_name:
                fixture_files.add(file_name)
    if not call_files:
        if fixture_files:
            return {"fixture_only": True}
        return None
    tests = sorted(call_files)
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


def discover_candidates(spec, profile, manifest, reference_root):
    """Build source-resolved function inventory for deterministic operation tasks."""
    reference_root = Path(reference_root)
    workloads = list(manifest.get("workloads", []))
    attribution_rows = {row.get("id"): row for row in
                        (profile.get("workload_attribution") or {}).get("results", [])}
    missing = [item["id"] for item in workloads
               if item.get("role") == "primary" and
               not isinstance((attribution_rows.get(item["id"]) or {}).get("profile"), dict)]
    if missing:
        shown = ", ".join(missing[:8])
        return {"schema": "discovery-inventory-v1", "decision_state": "blocked",
                "opportunities": [], "omitted": [],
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

    def attribute_rows(hotspots, *, profile_name):
        resolved_parts = []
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
                continue
            if path and not isinstance(path, str):
                add_diagnostic("unsafe_path", profile=profile_name, path=path,
                               line=line, function=function)
                continue
            if not path:
                if exclusive > 0:
                    add_diagnostic("native_only", profile=profile_name, line=line,
                                   function=function)
                continue
            mapped = path
            reason = source_classification(spec, mapped)
            if reason:
                if is_library_path(spec, mapped) and exclusive > 0:
                    add_diagnostic("excluded_test_source", classification_reason=reason,
                                   profile=profile_name, path=mapped, line=line,
                                   function=function, exclusive_seconds=exclusive)
                continue
            if not is_library_source(spec, mapped):
                continue
            if pinned_source_file(spec, reference_root, mapped) is None:
                add_diagnostic("unsafe_path", profile=profile_name, path=mapped,
                               line=line, function=function)
                continue
            if not mapped.endswith(".py"):
                if exclusive > 0:
                    add_diagnostic("native_only", profile=profile_name, path=mapped,
                                   line=line, function=function)
                continue
            index = load_index(indexes, spec, reference_root, mapped)
            if index is None:
                add_diagnostic("unmapped_generated" if exclusive > 0 else "unresolved_source",
                               profile=profile_name, path=mapped, line=line, function=function)
                continue
            matched = match_frame(index, function, line if isinstance(line, int) else -1, path=mapped)
            if matched.diagnostic:
                add_diagnostic(matched.diagnostic["code"], profile=profile_name,
                               exclusive_seconds=exclusive, **{
                                   key: value for key, value in matched.diagnostic.items() if key != "code"})
                continue
            identity = matched.identity
            if identity is None:
                add_diagnostic("unresolved_source", profile=profile_name, path=mapped,
                               line=line, function=function)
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
        return fsum_seconds(resolved_parts)

    suite_hotspots = profile.get("hotspots") or []
    suite_total = _profile_total(profile, suite_hotspots)
    suite_library = attribute_rows(suite_hotspots, profile_name="suite")

    workload_stats = {}
    undefined_primary = []
    for item in workloads:
        row = attribution_rows.get(item["id"]) or {}
        diagnostic = row.get("profile") or {}
        hotspots = diagnostic.get("hotspots") or []
        total = _profile_total(diagnostic, hotspots)
        library = attribute_rows(hotspots, profile_name=item["id"])
        wall = _wall_seconds(row)
        if item.get("role") == "primary" and library <= 0:
            undefined_primary.append(item["id"])
        workload_stats[item["id"]] = {
            "role": item.get("role") or row.get("role"),
            "library": library, "total": total, "wall": wall,
        }

    if undefined_primary:
        add_diagnostic("undefined_primary_share", workloads=undefined_primary)

    for item in (profile.get("profiler_conflicts") or []):
        add_diagnostic("profiler_conflict", **item)

    omitted = []
    candidates = []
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
            "tests": tests,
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
    has_resolved_positive = any(row["primary_share"] > 0 or row["regression_share"] > 0
                                or row["suite_share"] > 0 or row["suite"]["exclusive_seconds"] > 0
                                or any(item["exclusive_seconds"] > 0 for item in row["workloads"])
                                for row in candidates)

    if not has_resolved_positive and unresolved_positive:
        blocker = {"stage": "discovery", "code": "unresolved-source-attribution",
                   "reason": "positive library time could not be attributed to source",
                   "remedy": "inspect attribution_diagnostics before discovery"}
        return {"schema": "discovery-inventory-v1", "decision_state": "blocked",
                "opportunities": candidates, "omitted": omitted,
                "attribution_diagnostics": diagnostics, "blocker": blocker}
    return {"schema": "discovery-inventory-v1", "decision_state": "inventory-ready",
            "opportunities": candidates, "omitted": omitted,
            "attribution_diagnostics": diagnostics,
            "python": profile.get("python") or python_identity()}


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

    def baseline(self, *, aggregate_profile=False):
        if (getattr(self.spec, "contract", None) or {}).get("contract_version", 0) >= 3:
            return self._run("reference", aggregate_profile=aggregate_profile)
        if not self.spec.tests:
            raise ValueError("project has no discoverable tests; baseline is blocked until tests are supplied")
        manifest = self._install_test_dependencies()
        if manifest:
            dump(self.root / "runs/bundle/project-test-dependencies.json", manifest)
        return self._run("reference")

    def _run(self, tree, *, aggregate_profile=False):
        if (getattr(self.spec, "contract", None) or {}).get("contract_version", 0) >= 3:
            from .project_build import build_source_wheel
            from .project_tests import run_project_tests
            artifacts = self.root / "runs/controller/project-artifacts"
            wheel = build_source_wheel(self.root, self.spec.contract, artifacts, self.sandbox, tree=tree)
            from .project_build import locked_wheels
            from .project_package import install_public_wheel
            installed = install_public_wheel(
                wheel, self.scratch / "reference-benchmark-site", python=Path(self.python),
                sandbox=self.sandbox, dependency_wheels=locked_wheels(self.root, artifacts))
            modes = ("none", "cprofile") if aggregate_profile else ("none", "cprofile", "tracemalloc")
            report = run_project_tests(self.root, self.spec.contract, wheel, artifacts,
                                       self.sandbox, tree=tree, modes=modes,
                                       timeout=self.timeout,
                                       aggregate_profile=aggregate_profile)
            modes = report.get("modes") or {}
            correctness = modes.get("none") or report
            profiled = modes.get("cprofile") or {}
            report["correctness_passed"] = bool(correctness.get("passed"))
            report["baseline_test_run"] = {"passed": correctness.get("passed"),
                "returncode": correctness.get("returncode"), "count": correctness.get("count"),
                "executed": correctness.get("executed"), "output": (correctness.get("output") or "")[-3000:]}
            report["profiled_test_run_passed"] = bool(profiled.get("passed"))
            report["profiled_test_run_exit"] = profiled.get("pytest_exit", profiled.get("returncode"))
            if not profiled.get("passed"):
                report["profiled_test_run_output"] = (profiled.get("output") or "")[-3000:]
            report["passed"] = report["correctness_passed"]
            report["pytest_exit"] = correctness.get("pytest_exit", 0 if report["passed"] else 1)
            report.setdefault("hotspots", [])
            report.setdefault("allocation_sites", [])
            if not report["passed"]:
                report["blocker"] = correctness.get("blocker") or report.get("blocker")
            elif not report["hotspots"] and not report["allocation_sites"]:
                report["passed"] = False
                report["blocker"] = {"stage": "profile", "code": "profile-evidence-empty",
                    "reason": "instrumented profile produced no hotspot or allocation evidence",
                    "remedy": "inspect the profile runner and selected test workload"}
            report.setdefault("pytest_exit", 0 if report["passed"] else 1)
            report["reference_wheel"] = {"path": str(wheel),
                "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                "installation": installed}
            report["profile_hash"] = hashlib.sha256(json.dumps({"hotspots": report.get("hotspots", []),
                "allocation_sites": report.get("allocation_sites", [])}, sort_keys=True).encode()).hexdigest()
            report.update(profile_metadata("suite", "split"))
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
            report = None
            for line in reversed(result.output.splitlines()):
                try:
                    report = json.loads(line)
                    if isinstance(report, dict) and isinstance(report.get("results"), list):
                        break
                except json.JSONDecodeError:
                    continue
            if not isinstance(report, dict) or not isinstance(report.get("results"), list):
                raise RuntimeError(f"{tree} workload {item['id']} returned no benchmark JSON report")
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


def parse_discovery_py_spy_raw(raw):
    """Count only target-region samples, splitting native from Python stacks."""
    python_samples = native_samples = unclassified_samples = 0
    function_samples = {}
    for line in raw.decode("utf-8", "replace").splitlines():
        if "discovery_timed_region" not in line:
            continue
        stack, _, count_text = line.rpartition(" ")
        try:
            count = max(0, int(count_text))
        except ValueError:
            continue
        frames = stack.split(";")
        # Folded stacks run from root to leaf. libc/libpython and native
        # callers can appear below active Python frames; only the executing
        # leaf determines whether this sample is Python or native work.
        leaf = frames[-1]
        parsed = _py_spy_frame(leaf)
        if parsed:
            python_samples += count
            identity = "::".join(parsed)
            function_samples[identity] = function_samples.get(identity, 0) + count
        elif " (" in leaf and leaf.endswith(")") and ".py" not in leaf:
            # Includes C builtins compiled into the Python executable (e.g.
            # _sre), as well as extension modules and libc.
            native_samples += count
        else:
            unclassified_samples += count
    return {"python_samples": python_samples, "native_samples": native_samples,
            "unclassified_samples": unclassified_samples,
            "sample_count": python_samples + native_samples + unclassified_samples,
            "python_function_samples": dict(sorted(function_samples.items()))}


def py_spy_process_samples(raw):
    """Count every folded sample, including stacks outside the timed region."""
    total = 0
    for line in raw.decode("utf-8", "replace").splitlines():
        _, _, count_text = line.rpartition(" ")
        try:
            total += max(0, int(count_text))
        except ValueError:
            continue
    return total


def setup_dominated_region(region_samples, process_samples, window_seconds, api_invocations):
    """True when py-spy kept up but the timed region was only a sliver of the process.

    Scenario setup stays outside ``discovery_timed_region``. A cheap run can then
    collect far fewer than the target-sample minimum even though the capture
    itself ran for the full window. That is a complete observation of a short
    call, not a sampler that fell behind its rate.
    """
    if (type(region_samples) is not int or type(process_samples) is not int or
            type(api_invocations) is not int):
        return False
    if (region_samples < 0 or process_samples <= region_samples or api_invocations <= 0 or
            type(window_seconds) not in (int, float) or window_seconds <= 0):
        return False
    full_rate = int(window_seconds * 500 * 0.5)
    return process_samples >= full_rate and region_samples * 4 < process_samples


def _py_spy_frame(frame):
    """Parse py-spy's folded ``function (path.py:line)`` frame label."""
    if " (" not in frame or not frame.endswith(")"):
        return None
    function, location = frame.rsplit(" (", 1)
    location = location[:-1]
    path, separator, line = location.rpartition(":")
    if not separator or not line.isdigit() or not path.endswith(".py"):
        return None
    return path, f"{function}:{line}"


def _complete_discovery_row(row, samples, profile, spy_repetitions, tier="full"):
    """Only reuse complete controller-owned discovery measurements."""
    if not isinstance(row, dict) or row.get("timing_target_met") is not True:
        return False
    timings = row.get("samples_ns") or []
    if not isinstance(timings, list) or len(timings) != samples or any(type(value) not in (int, float) or
            not math.isfinite(value) or value <= 0 for value in timings):
        return False
    if profile and not isinstance(row.get("profile"), dict):
        return False
    evidence = row.get("discovery_profile") or {}
    if not isinstance(evidence, dict):
        return False
    spy = evidence.get("py_spy") or {}
    if not isinstance(spy, dict):
        return False
    repetitions = spy.get("repetitions") or []
    minimum_samples = (DISCOVERY_QUICK_CAPTURE_MIN_SAMPLES if tier == "quick" else 1000)
    return (evidence.get("complete") is True and spy.get("complete") is True
            and isinstance(repetitions, list) and len(repetitions) == spy_repetitions and all(
                isinstance(item, dict) and item.get("complete") is True
                and type(item.get("sample_count")) is int and (
                    item["sample_count"] >= minimum_samples or item.get("sparse_region") is True)
                for item in repetitions))


def discovery_worker_count(requested, workload_count):
    """Cap measurement workers at three while reserving one CPU for the VM."""
    try:
        cpus = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        cpus = os.cpu_count() or 1
    limit = min(3, max(1, cpus - 1), max(1, workload_count))
    if requested is not None and (type(requested) is not int or requested < 1):
        raise ValueError("discovery_workers must be a positive integer")
    return min(requested, limit) if requested is not None else limit


def _execute_workloads_parallel(spec, value, *, tree, samples, package_root_override,
        profile, timing_mode, workload_path, checkpoint_dir, checkpoint_identity,
        workers, profiler, discovery_tier="full", batch_size_hints=None):
    try:
        allowed_cpus = sorted(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        allowed_cpus = []
    assigned_cpus = [allowed_cpus[(index + 1) % len(allowed_cpus)] for index in range(workers)] if allowed_cpus else [None] * workers
    scratch = Path(profiler.scratch)
    manifest_root = Path(tempfile.mkdtemp(prefix="discovery-workers-", dir=scratch))
    batch_size_hints = batch_size_hints or {}
    queue = Queue()
    # Start larger workloads first, then let each worker pull the next item.
    for pair in sorted(enumerate(value["workloads"]), key=lambda pair: (
            -len(json.dumps(pair[1], sort_keys=True)), pair[0])):
        queue.put(pair)
    for _ in range(workers):
        queue.put(None)

    def run_batch(worker_index):
        completed = []
        previous_batch_size = None
        while True:
            pair = queue.get()
            if pair is None:
                return completed
            index, item = pair
            subset = {**value, "workloads": [item]}
            subset_path = manifest_root / f"workload-{index}.json"
            dump(subset_path, subset)
            result = execute_workloads(spec, subset, tree, samples=samples,
                package_root_override=package_root_override, profile=profile,
                timing_mode=timing_mode, discovery_profile=True,
                workload_path=subset_path, checkpoint_dir=checkpoint_dir,
                checkpoint_identity=checkpoint_identity, parallel_workers=1,
                benchmark_cpu=assigned_cpus[worker_index], _profiler=profiler,
                _progress_prefix=f"worker {worker_index + 1}/{workers}",
                discovery_tier=discovery_tier, require_primary=False,
                batch_size_hints={item["id"]: batch_size_hints[item["id"]]}
                    if item["id"] in batch_size_hints else
                    ({item["id"]: previous_batch_size} if previous_batch_size else None))
            measured_row = result["results"][0]
            batches = measured_row.get("timing_batch_sizes") or []
            if batches:
                previous_batch_size = int(batches[-1])
            completed.append((index, measured_row))

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            completed = list(pool.map(run_batch, range(workers)))
    finally:
        shutil.rmtree(manifest_root, ignore_errors=True)
    rows = [None] * len(value["workloads"])
    for batch in completed:
        for index, row in batch:
            rows[index] = row
    if any(row is None for row in rows):
        raise RuntimeError("parallel discovery profiling returned missing workload results")
    return {"results": rows, "workloads": value,
            "workload_hash": workload_hash(value),
            "profiling_workers": workers}


def _manifest_is_frozen_subset(manifest, frozen_path, *, require_primary=True):
    """Allow exact controller-selected cases without allowing workload edits."""
    try:
        selected = validate_workloads(manifest, require_primary=require_primary)
        pinned = validate_workloads(json.loads(Path(frozen_path).read_text()), require_primary=False)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return False
    pinned_rows = {row["id"]: row for row in pinned["workloads"]}
    return all(pinned_rows.get(row["id"]) == row for row in selected["workloads"])


def execute_workloads(spec, manifest, tree="reference", *, samples=9, package_root_override=None,
                      profile=False, timing_mode="final", discovery_profile=False,
                      workload_path=None, checkpoint_dir=None, checkpoint_identity=None,
                      parallel_workers=None, benchmark_cpu=None, _profiler=None,
                      _progress_prefix=None, discovery_tier="full",
                      batch_size_hints=None, minimum_batch_seconds=None,
                      require_primary=True, python_override=None):
    value = validate_workloads(manifest, require_primary=require_primary)
    if timing_mode not in {"smoke", "search", "final", "diagnostic", "discovery"}:
        raise ValueError("timing_mode must be smoke, search, or final")
    if minimum_batch_seconds is not None and (type(minimum_batch_seconds) not in (int, float)
            or not 0 < minimum_batch_seconds <= 5):
        raise ValueError("minimum timing batch must be between zero and five seconds")
    if type(samples) is not int or samples < 1 or samples > 9:
        raise ValueError("project process sample count must be between one and nine")
    if checkpoint_dir is not None or checkpoint_identity is not None:
        if (checkpoint_dir is None or not isinstance(checkpoint_identity, dict) or
                tree != "reference" or timing_mode != "discovery" or not discovery_profile):
            raise ValueError("checkpoints require reference discovery and an explicit identity")
        checkpoint_dir = Path(checkpoint_dir)
        if checkpoint_dir.is_symlink():
            raise ValueError("discovery checkpoint directory must not be a symlink")
        checkpoint_dir.mkdir(parents=True, exist_ok=True)
    path = Path(workload_path) if workload_path else Path(spec.root) / "runs" / "bundle" / "frozen-workloads.json"
    if not path.is_file() or not _manifest_is_frozen_subset(value, path,
                                                            require_primary=require_primary):
        raise ValueError("workloads must be frozen before any candidate run")
    if parallel_workers is not None and not discovery_profile:
        raise ValueError("parallel workers are only supported for discovery profiling")
    if benchmark_cpu is not None and (type(benchmark_cpu) is not int or benchmark_cpu < 0):
        raise ValueError("benchmark_cpu must be a non-negative CPU index")
    if discovery_tier not in {"quick", "full"}:
        raise ValueError("discovery_tier must be quick or full")
    batch_size_hints = batch_size_hints or {}
    if discovery_profile:
        workers = discovery_worker_count(parallel_workers, len(value["workloads"]))
        if workers > 1:
            profiler = _profiler or ProjectProfiler(spec,
                extra_readable=(package_root_override,) if package_root_override else ())
            print(f"portlab: profiling {len(value['workloads'])} discovery workloads with {workers} workers",
                  file=sys.stderr, flush=True)
            return _execute_workloads_parallel(spec, value, tree=tree, samples=samples,
                package_root_override=package_root_override, profile=profile,
                timing_mode=timing_mode, workload_path=path,
                checkpoint_dir=checkpoint_dir, checkpoint_identity=checkpoint_identity,
                workers=workers, profiler=profiler, discovery_tier=discovery_tier,
                batch_size_hints=batch_size_hints)
    sandbox = _profiler
    python = Path(python_override) if python_override is not None else ROOT / ".venv/bin/python"
    results = []
    spy_indices = ([0] if discovery_tier == "quick" else
                   sorted({0, samples - 1})[:DISCOVERY_PY_SPY_REPETITIONS])
    for item in value["workloads"]:
        checkpoint_path = None
        if checkpoint_dir is not None:
            binding = {"version": DISCOVERY_EXECUTION_VERSION, "identity": checkpoint_identity,
                       "workload": item, "samples": samples, "profile": profile,
                       "py_spy_indices": spy_indices, "tier": discovery_tier}
            token = hashlib.sha256(json.dumps(binding, sort_keys=True,
                separators=(",", ":")).encode()).hexdigest()
            checkpoint_path = checkpoint_dir / (token + ".json")
            if checkpoint_path.is_symlink():
                raise ValueError("discovery checkpoint must not be a symlink")
            try:
                cached = json.loads(checkpoint_path.read_text())
            except (FileNotFoundError, ValueError):
                cached = {}
            if not isinstance(cached, dict):
                cached = {}
            row = cached.get("result")
            if (cached.get("binding") == binding and isinstance(row, dict)
                    and row.get("id") == item["id"] and row.get("role") == item["role"]
                    and _complete_discovery_row(row, samples, profile, len(spy_indices), discovery_tier)):
                results.append(row)
                print(f"portlab: discovery {len(results)}/{len(value['workloads'])} {item['id']} cached",
                      file=sys.stderr, flush=True)
                continue
        if sandbox is None:
            sandbox = ProjectProfiler(spec, extra_readable=(package_root_override,) if package_root_override else ())
        single = {"schema_version": 1, "workloads": [item]}
        single_path = sandbox.scratch / f"{tree}-{item['id']}.json"
        dump(single_path, single)
        samples_ns, rss, observed, native_calls, route_observations, benchmark_environments = [], [], None, [], [], []
        native_exports = set()
        launch_seconds = []
        timing_batches, calibration_times, calibration_targets, observation_times = [], [], [], []
        calibration_api_invocations, timing_api_invocations, process_seconds = [], [], []
        api_invocation_counts = {}
        smoke_observations = []
        attribution = None
        reference_native_symbols = None
        discovery_attribution = None
        py_spy_evidence = None
        py_spy_runs = []
        for sample in range(samples):
            spy_seconds = 2.1
            package_root = package_root_override or (Path(spec.root) / tree / spec.import_root)
            isolated = (getattr(spec, "environment_lock", None) or {}).get("schema_version") == 2
            if isolated:
                if package_root_override is None:
                    raise ValueError("locked project workloads require an installed reference or candidate wheel")
                python = (Path(python_override) if python_override is not None else
                          Path(package_root).parents[2] / "bin/python")
                if not python.is_file():
                    raise ValueError("installed wheel execution environment is missing")
            command = [str(python), "-P", "-m", "harness.project_benchmark", "--package-root",
                       str(package_root), "--workload-file", str(single_path),
                       "--mode", timing_mode]
            if isolated:
                command = [str(python), "-I", str(ROOT / "harness/project_benchmark.py"),
                           "--package-root", str(package_root), "--workload-file", str(single_path),
                           "--mode", timing_mode]
            if minimum_batch_seconds is not None:
                command.extend(["--minimum-batch-seconds", str(minimum_batch_seconds)])
            if timing_mode == "discovery":
                command.extend(["--discovery-tier", discovery_tier])
                hint = batch_size_hints.get(item["id"])
                if hint is not None:
                    command.extend(["--batch-size-hint", str(hint)])
            if tree == "reference":
                command.append("--reference-baseline")
            result_path = sandbox.scratch / f"{tree}-{item['id']}-{sample}.result.json"
            result_path.unlink(missing_ok=True)
            command.extend(["--result-file", str(result_path)])
            if profile and sample == 0:
                command.append("--profile")
            if discovery_profile and sample == 0:
                command.append("--discovery-profile")
            collect_spy = discovery_profile and sample in spy_indices
            if collect_spy:
                py_spy = ROOT / ".toolchain/py-spy/py-spy"
                raw_path = sandbox.scratch / f"{tree}-{item['id']}-{sample}.pyspy.raw"
                capture_count_path = Path(str(raw_path) + ".counts.json")
                raw_path.unlink(missing_ok=True)
                capture_count_path.unlink(missing_ok=True)
                if not py_spy.is_file():
                    py_spy_runs.append({"complete": False, "reason": "py-spy-not-installed"})
                else:
                    command.extend(["--py-spy", str(py_spy), "--py-spy-output", str(raw_path)])
            cwd = package_root_override or (Path(spec.root) / tree)
            extra_env = {"PORTLAB_NATIVE_EXTENSION_IMPORT_NAME":
                         spec.adapter.get("extension_import_name", "")}
            if benchmark_cpu is not None:
                extra_env["PORTLAB_BENCHMARK_CPU"] = str(benchmark_cpu)
            if isolated:
                from .project_build import project_env
                extra_env.update(project_env(python))
            elif package_root_override is not None:
                extra_env["PYTHONPATH"] = f"{package_root_override}:{ROOT}"
            log_path = sandbox.scratch / f"{tree}-{item['id']}-{sample}.log"
            # A busy host can make py-spy fall behind its 500 Hz target.
            # Retry only the capture when timing already succeeded. Repeating
            # warmup, monitoring and calibration cannot improve a short capture.
            # Never combine short captures into an allegedly complete one.
            # Tiny library calls can spend most samples in scenario dispatch or
            # state setup. Give those captures a longer bounded window too.
            capture_windows = (DISCOVERY_QUICK_CAPTURE_WINDOWS
                               if discovery_tier == "quick" else (2.1, 4.1))
            spy_attempts = len(capture_windows) if collect_spy and py_spy.is_file() else 1
            capture_attempt_api_invocations = 0
            sparse_region = False
            for spy_attempt in range(spy_attempts):
                capture_only = spy_attempt > 0 and result_path.is_file()
                if not capture_only:
                    result_path.unlink(missing_ok=True)
                if collect_spy and py_spy.is_file():
                    raw_path.unlink(missing_ok=True)
                    capture_count_path.unlink(missing_ok=True)
                attempt_command = command
                if collect_spy and py_spy.is_file():
                    spy_seconds = capture_windows[spy_attempt]
                    attempt_command = [*command, "--discovery-sample-seconds", str(spy_seconds)]
                    if capture_only:
                        for flag in ("--profile", "--discovery-profile"):
                            if flag in attempt_command:
                                attempt_command.remove(flag)
                        result_index = attempt_command.index("--result-file")
                        del attempt_command[result_index:result_index + 2]
                        attempt_command.append("--discovery-capture-only")
                result = sandbox.sandbox.run(attempt_command, cwd=cwd,
                    timeout=sandbox.timeout + (15 if discovery_profile else 0),
                    output_limit=sandbox.output_chars,
                    log=log_path,
                    extra_env=extra_env)
                if result.returncode and not result_path.is_file():
                    break
                if not collect_spy or not py_spy.is_file():
                    break
                raw = raw_path.read_bytes() if raw_path.is_file() else b""
                count = parse_discovery_py_spy_raw(raw)["sample_count"]
                attempt_invocations = 0
                try:
                    attempt_counts = json.loads(capture_count_path.read_text()).get("api_invocations", {})
                    attempt_invocations = int(attempt_counts.get(item["id"], 0) or 0)
                    capture_attempt_api_invocations += attempt_invocations
                except (OSError, ValueError, AttributeError, TypeError):
                    pass
                minimum_count = (DISCOVERY_QUICK_CAPTURE_MIN_SAMPLES
                                 if discovery_tier == "quick" else 1000)
                if count >= minimum_count:
                    break
                process_samples = py_spy_process_samples(raw)
                if (spy_attempt + 1 == spy_attempts and setup_dominated_region(
                        count, process_samples, spy_seconds, attempt_invocations)):
                    sparse_region = True
                    print(f"portlab: discovery {item['id']} process sample {sample} py-spy "
                          f"collected {count}/{minimum_count} target samples from a full "
                          f"{process_samples}-sample capture; setup outside the timed region "
                          "accounts for the rest", file=sys.stderr, flush=True)
                    break
                if spy_attempt + 1 == spy_attempts:
                    raise RuntimeError(
                        f"{tree} workload {item['id']} process sample {sample} py-spy "
                        f"collected {count}/{minimum_count} target samples after {spy_attempts} attempts")
                print(f"portlab: discovery {item['id']} process sample {sample} py-spy "
                      f"collected {count}/{minimum_count} target samples; retry {spy_attempt + 1}/"
                      f"{spy_attempts - 1} with a longer window", file=sys.stderr, flush=True)
            if result_path.is_file():
                report = json.loads(result_path.read_text())
            elif result.returncode:
                raise RuntimeError(f"{tree} workload {item['id']} failed: {result.output[-3000:]}")
            else:
                output = result.output
                if "[output truncated" in output and log_path.is_file():
                    output = log_path.read_text(errors="replace")
                payload = next((line for line in reversed(output.splitlines()) if line.startswith("{")), "")
                if not payload:
                    raise RuntimeError(f"{tree} workload {item['id']} returned no JSON result: {output[-1000:]}")
                report = json.loads(payload)
            record = report["results"][0]
            if collect_spy and py_spy.is_file():
                raw_path = sandbox.scratch / f"{tree}-{item['id']}-{sample}.pyspy.raw"
                raw = raw_path.read_bytes() if raw_path.is_file() else b""
                parsed_samples = parse_discovery_py_spy_raw(raw)
                mapped_function_samples = {}
                for identity, count in parsed_samples["python_function_samples"].items():
                    source, separator, function = identity.partition("::")
                    mapped = map_installed_path(spec, source)
                    if mapped and separator:
                        key = f"{mapped}::{function}"
                        mapped_function_samples[key] = mapped_function_samples.get(key, 0) + count
                raw_artifact = None
                if raw and checkpoint_dir is not None:
                    raw_root = Path(spec.root) / "runs/bundle/discovery-profiles" / discovery_tier / "raw"
                    raw_root.mkdir(parents=True, exist_ok=True)
                    attempt = int((checkpoint_identity or {}).get("attribution_retry", 0))
                    raw_name = hashlib.sha256(
                        f"{discovery_tier}:{attempt}:{item['id']}:{sample}".encode()).hexdigest()
                    raw_name += "-" + hashlib.sha256(raw).hexdigest() + ".folded"
                    raw_destination = raw_root / raw_name
                    if raw_destination.is_symlink():
                        raise ValueError("discovery raw capture artifact is a symlink")
                    if raw_destination.exists():
                        if raw_destination.read_bytes() != raw:
                            raise ValueError("discovery raw capture artifact failed its hash")
                    else:
                        raw_destination.write_bytes(raw)
                    raw_artifact = raw_destination.relative_to(Path(spec.root)).as_posix()
                minimum_samples = (DISCOVERY_QUICK_CAPTURE_MIN_SAMPLES
                                   if discovery_tier == "quick" else 1000)
                py_spy_runs.append({
                    "complete": bool(raw) and (parsed_samples["sample_count"] >= minimum_samples
                                               or sparse_region),
                    "sparse_region": sparse_region,
                    "version": "0.4.2",
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    **{key: value for key, value in parsed_samples.items()
                       if key != "python_function_samples"},
                    "python_function_samples": mapped_function_samples,
                    "raw_capture_artifact": raw_artifact,
                    "rate_hz": 500, "duration_seconds": spy_seconds,
                    "minimum_samples": minimum_samples,
                    "api_invocations": capture_attempt_api_invocations,
                    "native": True})
                raw_path.unlink(missing_ok=True)
                capture_count_path.unlink(missing_ok=True)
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
            if "native_accounting_protocol" in record:
                if record["native_accounting_protocol"] != "cold-warm-v1":
                    raise ValueError("unsupported native-call accounting protocol")
                smoke_observations.append(record.get("smoke_observations"))
            native_exports.update(record.get("native_exports", []))
            if isinstance(record.get("route_observation"), dict):
                route_observations.append(record["route_observation"])
            timing_batches.append(record.get("timing_batch_size", 1))
            calibration_times.append(record.get("timing_calibration_seconds", 0.0))
            observation_times.append(record.get("discovery_observation_seconds", 0.0))
            calibration_targets.append(record.get("timing_target_met", False))
            launch = record.get("benchmark_launch_seconds")
            if type(launch) in {int, float}:
                launch_seconds.append(float(launch))
            calibration_api_invocations.append(int(record.get("timing_calibration_api_invocations", 0) or 0))
            timing_api_invocations.append(int(record.get("timing_api_invocations", 0) or 0))
            for phase, count in (record.get("api_invocation_counts") or {}).items():
                api_invocation_counts[phase] = api_invocation_counts.get(phase, 0) + int(count or 0)
            if type(getattr(result, "seconds", None)) in {int, float}:
                process_seconds.append(float(result.seconds))
            if sample == 0:
                attribution = record.get("profile")
                reference_native_symbols = record.get("reference_native_symbols")
                discovery_attribution = record.get("discovery_profile")
                if discovery_profile and isinstance(discovery_attribution, dict):
                    def mapped_identity(value):
                        source, separator, rest = value.partition("::")
                        mapped = map_installed_path(spec, source)
                        return f"{mapped}::{rest}" if mapped and separator else value
                    discovery_attribution["calls"] = {mapped_identity(key): value
                        for key, value in (discovery_attribution.get("calls") or {}).items()}
                    discovery_attribution["arguments"] = {mapped_identity(key): value
                        for key, value in (discovery_attribution.get("arguments") or {}).items()}
                    discovery_attribution["returns"] = {mapped_identity(key): value
                        for key, value in (discovery_attribution.get("returns") or {}).items()}
                    discovery_attribution["edges"] = [{**edge,
                        "caller": mapped_identity(edge.get("caller", "")),
                        "callee": mapped_identity(edge.get("callee", ""))}
                        for edge in discovery_attribution.get("edges", [])]
                    mapped_roots = {}
                    for key, calls in (discovery_attribution.get("entry_roots") or {}).items():
                        mapped = mapped_identity(key)
                        mapped_roots[mapped] = mapped_roots.get(mapped, 0) + int(calls or 0)
                    discovery_attribution["entry_roots"] = mapped_roots
                if attribution is not None:
                    median_wall = statistics.median(record.get("samples_ns", [])) / 1_000_000_000
                    attribution["unprofiled_wall_median_seconds"] = median_wall
                    attribution["profile_overhead_ratio"] = (
                        attribution["profiled_wall_seconds"] / median_wall if median_wall > 0 else None)
                    attribution.update(profile_metadata("workload"))
                    for hotspot in attribution.get("hotspots", []):
                        hotspot["source_path"] = map_installed_path(spec, hotspot.get("path"))
        if discovery_profile and isinstance(discovery_attribution, dict):
            py_spy_evidence = {"complete": len(py_spy_runs) == len(spy_indices) and all(
                row.get("complete") is True and (
                    row.get("sample_count", 0) > 0 or row.get("sparse_region") is True)
                for row in py_spy_runs), "version": "0.4.2", "rate_hz": 500,
                "instrumentation": "py-spy --native",
                "minimum_duration_seconds_per_repetition": (
                    DISCOVERY_QUICK_CAPTURE_SECONDS if discovery_tier == "quick" else 2.1),
                "durations_seconds": [row.get("duration_seconds") for row in py_spy_runs],
                "native": True,
                "process_sample_indices": spy_indices,
                "repetitions": py_spy_runs}
            discovery_attribution["py_spy"] = py_spy_evidence
        row = {"id": item["id"], "role": item["role"], "result": observed,
                        "samples_ns": samples_ns[:samples], "peak_rss_bytes": int(statistics.median(rss)),
                        "peak_rss_samples": rss, "native_timed_calls": native_calls,
                        "native_exports": sorted(native_exports),
                        "route_observations": route_observations,
                        "benchmark_environments": benchmark_environments,
                        "timing_batch_sizes": timing_batches,
                        "timing_calibration_seconds": calibration_times,
                        "discovery_observation_seconds": observation_times,
                        "timing_calibration_api_invocations": sum(calibration_api_invocations),
                        "timing_api_invocations": sum(timing_api_invocations),
                        "capture_api_invocations": sum(int(
                            repetition.get("api_invocations", 0) or 0)
                            for repetition in py_spy_runs),
                        "api_invocation_counts": api_invocation_counts,
                        "benchmark_process_seconds": sum(process_seconds),
                        "timing_target_met": all(calibration_targets),
                        "benchmark_launch_seconds": (statistics.median(launch_seconds)
                                                     if launch_seconds else None),
                        **({"profile": attribution} if profile else {}),
                        **({"reference_native_symbols": reference_native_symbols}
                           if reference_native_symbols is not None else {}),
                        **({"discovery_profile": discovery_attribution}
                           if discovery_profile else {})}
        if smoke_observations:
            if timing_mode != "smoke" or len(smoke_observations) != samples:
                raise ValueError("incomplete smoke phase evidence")
            row.update(native_accounting_protocol="cold-warm-v1", smoke_observations=smoke_observations)
        results.append(row)
        if checkpoint_path is not None and _complete_discovery_row(
                row, samples, profile, len(spy_indices), discovery_tier):
            dump(checkpoint_path, {"binding": binding, "result": row})
        if discovery_profile:
            prefix = f"{_progress_prefix} " if _progress_prefix else ""
            print(f"portlab: {prefix}discovery {len(results)}/{len(value['workloads'])} {item['id']} measured",
                  file=sys.stderr, flush=True)
    evidence = {"results": results}
    evidence["workloads"] = value
    evidence["workload_hash"] = workload_hash(value, require_primary=require_primary)
    return evidence


def execute_paired_workloads(spec, manifest, candidate_site, *,
                             samples=PROJECT_PAIRED_PROCESS_SAMPLES, reference_site=None,
                             mode="final", minimum_batch_seconds=None, checkpoint_dir=None,
                             max_duration_seconds=None, reference_python_override=None,
                             candidate_python_override=None, workload_path=None):
    """Collect fresh reference/candidate processes in alternating order."""
    expected_pairs = {"search": PROJECT_SEARCH_PROCESS_SAMPLES,
                      "final": PROJECT_PAIRED_PROCESS_SAMPLES,
                      "diagnostic": 3}.get(mode)
    if expected_pairs is None or samples != expected_pairs:
        raise ValueError(f"{mode} project comparison requires exactly {expected_pairs} alternating process pairs")
    reference = {"workloads": validate_workloads(manifest), "results": []}
    candidate = {"workloads": validate_workloads(manifest), "results": []}
    ref_rows = {item["id"]: {"samples_ns": [], "peak_rss_samples": [], "native_timed_calls": [],
                             "route_observations": [],
                             "benchmark_environments": [], "timing_batch_sizes": [], "timing_calibration_seconds": [],
                             "timing_target_met": []}
                for item in manifest["workloads"]}
    cand_rows = {item["id"]: {"samples_ns": [], "peak_rss_samples": [], "native_timed_calls": [],
                              "route_observations": [],
                              "benchmark_environments": [], "timing_batch_sizes": [], "timing_calibration_seconds": [],
                              "timing_target_met": []}
                 for item in manifest["workloads"]}
    results_by_id = {item["id"]: {"reference": None, "candidate": None} for item in manifest["workloads"]}
    timing_options = ({"minimum_batch_seconds": minimum_batch_seconds}
                      if minimum_batch_seconds is not None else {})
    if workload_path is not None:
        timing_options["workload_path"] = workload_path
    started = time.monotonic()
    for sample_index in range(samples):
        if max_duration_seconds is not None and time.monotonic() - started >= max_duration_seconds:
            raise TimeoutError(f"paired {mode} sampling exceeded {max_duration_seconds:g} seconds")
        checkpoint = (Path(checkpoint_dir) / f"{sample_index:04d}.json"
                      if checkpoint_dir is not None else None)
        if checkpoint is not None and checkpoint.is_file():
            pair = json.loads(checkpoint.read_text())
            before, after = pair["reference"], pair["candidate"]
            if sample_index:
                for side, evidence in (("reference", before), ("candidate", after)):
                    for row in evidence["results"]:
                        row.setdefault("result", results_by_id[row["id"]][side])
        elif sample_index % 2 == 0:
            before = execute_workloads(spec, manifest, "reference", samples=1,
                                       package_root_override=reference_site, timing_mode=mode,
                                       python_override=reference_python_override, **timing_options)
            after = execute_workloads(spec, manifest, "candidate", samples=1,
                                      package_root_override=candidate_site, timing_mode=mode,
                                      python_override=candidate_python_override, **timing_options)
        else:
            after = execute_workloads(spec, manifest, "candidate", samples=1,
                                      package_root_override=candidate_site, timing_mode=mode,
                                      python_override=candidate_python_override, **timing_options)
            before = execute_workloads(spec, manifest, "reference", samples=1,
                                       package_root_override=reference_site, timing_mode=mode,
                                       python_override=reference_python_override, **timing_options)
        if checkpoint is not None:
            for side, evidence in (("reference", before), ("candidate", after)):
                if (len(evidence["results"]) != len(results_by_id) or
                        {row["id"] for row in evidence["results"]} != results_by_id.keys()):
                    raise ValueError("final paired checkpoint has incomplete workload results")
                if sample_index and any(row["result"] != results_by_id[row["id"]][side]
                                        for row in evidence["results"]):
                    raise ValueError("workload output changed during final paired measurement")
            if not checkpoint.exists():
                fields = ("id", "samples_ns", "peak_rss_samples", "native_timed_calls", "route_observations",
                          "benchmark_environments", "timing_batch_sizes", "timing_calibration_seconds",
                          "timing_target_met") + (("result",) if sample_index == 0 else ())
                dump(checkpoint, {side: {"results": [{key: row[key] for key in fields if key in row}
                                                     for row in evidence["results"]]}
                                  for side, evidence in (("reference", before), ("candidate", after))})
                if sample_index == 0 or (sample_index + 1) % 10 == 0 or sample_index + 1 == samples:
                    print(f"portlab: final comparison {sample_index + 1}/{samples} process pairs complete",
                          file=sys.stderr, flush=True)
        for row in before["results"]:
            target = ref_rows[row["id"]]
            target["samples_ns"].extend(row["samples_ns"])
            target["peak_rss_samples"].extend(row["peak_rss_samples"])
            target["native_timed_calls"].extend(row["native_timed_calls"])
            target["route_observations"].extend(row.get("route_observations", []))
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
            target["route_observations"].extend(row.get("route_observations", []))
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
                         "route_observations": sample["route_observations"],
                         "benchmark_environments": sample["benchmark_environments"],
                         "timing_batch_sizes": sample["timing_batch_sizes"],
                         "timing_calibration_seconds": sample["timing_calibration_seconds"],
                         "timing_target_met": all(sample["timing_target_met"]),
                         "timing_mode": mode, "timing_batches_per_process": timing_batches})
    for record in (reference, candidate):
        record["workload_hash"] = workload_hash(manifest)
    return reference, candidate
