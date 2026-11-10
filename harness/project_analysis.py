"""Source-independent profiling, workload validation, and acceptance gates."""
from __future__ import annotations

from dataclasses import asdict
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

from .performance import interval, ratios
from .project_build import BuildBlocker
from .runtime import ROOT, clean_env, dump
from .sandbox import sandbox_for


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
                   "native_observation_module", "native_calls_per_call", "native_required", "projection", "case"}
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
            raise ValueError("projection must be a list of attribute or integer index operations")
        clean.append({"id": identifier, "module": module, "function": function, "role": role,
                      "args": args, "kwargs": kwargs, "native_observation_module": observation,
                      "native_calls_per_call": per_call, "native_required": required,
                      "projection": projection, "case": case})
    if not any(item["role"] == "primary" for item in clean):
        raise ValueError("at least one primary workload is required")
    return {"schema_version": 1, "workloads": clean}


def workload_hash(value):
    return hashlib.sha256(json.dumps(validate_workloads(value), sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def paired_compare(reference, candidate, *, minimum_improvement=.05, max_regression=.05):
    """Paired bootstrap over frozen whole-public-API workloads."""
    before = {row["id"]: row for row in reference["results"]}
    after = {row["id"]: row for row in candidate["results"]}
    if not before or before.keys() != after.keys():
        raise ValueError("reference and candidate workload sets differ")
    by_id = {row["id"]: row for row in reference["workloads"]["workloads"]}
    if (len(before) != len(reference["results"]) or len(after) != len(candidate["results"])
            or len(by_id) != len(reference["workloads"]["workloads"])
            or before.keys() != by_id.keys()):
        raise ValueError("comparison requires exactly one result for every frozen workload")
    cases, accepted_metrics = [], []
    for identifier in sorted(before):
        a, b = before[identifier], after[identifier]
        role = by_id[identifier]["role"]
        a_samples, b_samples = a["samples_ns"], b["samples_ns"]
        if len(a_samples) != 9 or len(b_samples) != 9 or any(
                not math.isfinite(float(n)) or n <= 0 for n in (*a_samples, *b_samples)):
            raise ValueError("each workload requires nine positive finite timing samples")
        speedup, speedup_ci = ratios(a_samples, b_samples)
        a_rss, b_rss = a["peak_rss_bytes"], b["peak_rss_bytes"]
        if a_rss <= 0 or b_rss <= 0:
            raise ValueError("peak RSS samples must be positive")
        before_rss = a.get("peak_rss_samples", [a_rss] * 9)
        after_rss = b.get("peak_rss_samples", [b_rss] * 9)
        if len(before_rss) != 9 or len(after_rss) != 9:
            raise ValueError("each workload requires nine peak RSS process samples")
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
        if role == "primary" and speedup_ci[0] >= 1 / (1 - minimum_improvement):
            accepted_metrics.append({"workload": identifier, "metric": "runtime",
                                     "improvement": 1 - 1 / speedup_ci[0]})
    regressions = [case["id"] for case in cases if case["regression_supported"]]
    # Sum runtimes, not speedup ratios: a tiny fast case must not outweigh a
    # slower case which dominates the actual suite's total runtime. Include
    # regression, fallback and invalid-input cases as well as primary cases.
    reference_total = sum(case["reference_median_ns"] for case in cases)
    candidate_total = sum(case["candidate_median_ns"] for case in cases)
    rng = random.Random(731)
    draws = []
    for _ in range(1500):
        totals = []
        for results in (before, after):
            totals.append(sum(statistics.median(rng.choices(results[key]["samples_ns"], k=9))
                              for key in sorted(before)))
        draws.append(totals[0] / totals[1])
    overall = {"available": True, "speedup": reference_total / candidate_total,
               "speedup_ci95": interval(draws),
               "runtime_improvement": 1 - candidate_total / reference_total,
               "reference_total_ns": reference_total, "candidate_total_ns": candidate_total,
               "workload_ids": sorted(before), "workload_count": len(before),
               "invocations_per_workload": 1,
               "method": "ratio_of_summed_median_runtimes",
               "ci95_method": "independent within-workload bootstrap of summed medians",
               "scope": "Frozen benchmark mix, one invocation per workload; sum of independently measured medians. Not a universal library or application speedup."}
    return {"passed": bool(accepted_metrics) and not regressions,
            "overall": overall,
            "accepted_metrics": accepted_metrics, "regressions": regressions, "cases": cases,
            "policy": {"minimum_improvement": minimum_improvement,
                       "max_regression": max_regression,
                       "regression_speedup_threshold": 1 / (1 + max_regression),
                       "regression_rule": "supported only when the upper endpoint of the 95% speedup CI is below the threshold",
                       "speedup_definition": "reference runtime divided by candidate runtime; values below 1 are slower",
                       "gate_metric": "runtime",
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


def rank_hotspots(report, *, stop_threshold=.05):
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
            "stop": best < stop_threshold,
            "best_suite_profile_hint": best,
            "reason": "suite-profile ranking hint is below 5%; workload evidence is still required" if best < stop_threshold else None,
            "stop_threshold": stop_threshold}


def workload_profile_opportunities(profile, attribution, *, stop_threshold=.05,
                                   max_profile_overhead=5.0, conservative_fraction=.25):
    """Estimate per-workload removable CPU from direct workload profiles.

    The unprofiled median wall time is the denominator. Per-function cProfile
    self time is an optimistic upper bound and is discounted before it can be
    used to order work. A high profiler-overhead ratio makes that workload
    unusable for stopping decisions.
    """
    workload_rows = {row.get("id"): row for row in attribution.get("results", [])}
    opportunities = []
    for hotspot in profile.get("hotspots", []):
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
            # cProfile's function self-time includes per-event instrumentation
            # cost. Discount it by the observed profiler wall-overhead ratio
            # before comparing it with the independent, unprofiled median.
            # This is deliberately conservative; the resulting number is a
            # screening bound, not a prediction of candidate performance.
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
                "bound_semantics": "screening bound for an experiment, not measured candidate speedup",
                "conservative_return_bound": bound, "reliable": reliable})
        primary = [row for row in estimates if row["role"] == "primary" and row["reliable"]]
        best = max((row["conservative_return_bound"] for row in primary), default=0.0)
        opportunities.append({"path": path, "line": line, "function": function,
                              "workload_estimates": estimates,
                              "estimated_runtime_return": best,
                              "workload_ids": [row["workload_id"] for row in estimates]})
    opportunities.sort(key=lambda row: (-row["estimated_runtime_return"],
                                        row["path"] or "", row["line"] or 0,
                                        row["function"] or ""))
    for index, row in enumerate(opportunities, 1):
        row["rank"] = index
    evidence_complete = bool(workload_rows) and all(
        len(row.get("samples_ns", [])) == 9 and isinstance(row.get("profile"), dict)
        for row in workload_rows.values())
    best = max((row["estimated_runtime_return"] for row in opportunities), default=0)
    # A usable profile for one case cannot rule out an opportunity in another
    # primary case. Regression-only cases need correctness/regression checks,
    # but are not performance witnesses and do not justify stopping the search.
    primary_ids = {identifier for identifier, row in workload_rows.items()
                   if row.get("role") == "primary"}
    reliable_primary_ids = {row["workload_id"] for item in opportunities
                            for row in item["workload_estimates"]
                            if row["role"] == "primary" and row["reliable"]}
    primary_evidence_complete = bool(primary_ids) and primary_ids <= reliable_primary_ids
    stop = evidence_complete and primary_evidence_complete and (best < stop_threshold)
    if not evidence_complete or (not primary_evidence_complete and best < stop_threshold):
        reason = "per-workload attribution is incomplete or too noisy to make a stopping decision"
        decision_state = "insufficient-evidence"
    elif stop:
        reason = "all profiled per-workload conservative CPU bounds are below the 5% stop threshold"
        decision_state = "no-worthwhile-opportunity"
    else:
        reason = None
        decision_state = "actionable-opportunity"
    return {"opportunities": opportunities, "stop": stop,
            "best_conservative_return": best, "stop_reason": reason,
            "evidence_complete": evidence_complete,
            "primary_evidence_complete": primary_evidence_complete,
            "estimate_semantics": "screening bounds use unprofiled medians; cProfile wall time is diagnostic only; candidate acceptance requires paired comparison",
            "decision_state": decision_state,
            "max_profile_overhead": max_profile_overhead,
            "conservative_fraction": conservative_fraction}


def research_profile(spec, reference):
    """Build a prompt-sized inventory from library code, excluding its tests."""
    adapter = getattr(spec, "adapter", None) or {}
    if adapter.get("module_file"):
        source_paths = {adapter["module_file"]}
        prefixes = ()
    else:
        packages = adapter.get("modules") or [spec.package]
        prefixes = tuple((Path(spec.import_root) / package).as_posix().strip(".").rstrip("/") + "/"
                         for package in packages)
        source_paths = set()
    code_hotspots = [row for row in reference.get("hotspots", [])
                     if row.get("path", "") in source_paths or row.get("path", "").startswith(prefixes)]
    code_allocations = [row for row in reference.get("allocation_sites", [])
                        if (row.get("path") or "") in source_paths or (row.get("path") or "").startswith(prefixes)]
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
    }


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
        installer = _installer_python(ROOT / ".toolchain/project-installer-24.2", ROOT / ".venv/bin/python")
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
            if not baseline["passed"]:
                report["blocker"] = baseline.get("blocker")
                report["pytest_exit"] = baseline.get("pytest_exit", 1)
            elif not report["hotspots"] and not report["allocation_sites"]:
                report["passed"] = False
                report["blocker"] = {"stage": "profile", "code": "profile-evidence-empty",
                    "reason": "instrumented profile produced no hotspot or allocation evidence",
                    "remedy": "inspect the profile runner and selected test workload"}
            report.setdefault("pytest_exit", 0 if report["passed"] else 1)
            report.setdefault("hotspots", [])
            report.setdefault("allocation_sites", [])
            report["profile_hash"] = hashlib.sha256(json.dumps({"hotspots": report.get("hotspots", []),
                "allocation_sites": report.get("allocation_sites", [])}, sort_keys=True).encode()).hexdigest()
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
                      profile=False):
    value = validate_workloads(manifest)
    if type(samples) is not int or samples < 1 or samples > 9:
        raise ValueError("project process sample count must be between one and nine")
    path = Path(spec.root) / "runs" / "bundle" / "frozen-workloads.json"
    if not path.is_file() or workload_hash(json.loads(path.read_text())) != workload_hash(value):
        raise ValueError("workloads must be frozen before any candidate run")
    sandbox = ProjectProfiler(spec, extra_readable=(package_root_override,) if package_root_override else ())
    python = ROOT / ".venv/bin/python"
    results = []
    for item in value["workloads"]:
        single = {"schema_version": 1, "workloads": [item]}
        single_path = sandbox.scratch / f"{tree}-{item['id']}.json"
        dump(single_path, single)
        samples_ns, rss, observed, native_calls = [], [], None, []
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
                       str(package_root), "--workload-file", str(single_path)]
            if isolated:
                command = [str(python), "-I", str(ROOT / "harness/project_benchmark.py"),
                           "--package-root", str(package_root), "--workload-file", str(single_path)]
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
            if observed is not None and observed != record["result"]:
                raise ValueError(f"workload result was unstable: {item['id']}")
            observed = record["result"]
            samples_ns.append(int(statistics.median(record["samples_ns"])))
            rss.append(record["peak_rss_bytes"])
            native_calls.append(record.get("native_timed_calls"))
            if sample == 0:
                attribution = record.get("profile")
                if attribution is not None:
                    median_wall = statistics.median(record.get("samples_ns", [])) / 1_000_000_000
                    attribution["unprofiled_wall_median_seconds"] = median_wall
                    attribution["profile_overhead_ratio"] = (
                        attribution["profiled_wall_seconds"] / median_wall if median_wall > 0 else None)
                    modules = spec.adapter.get("modules") or ([spec.package] if spec.package else [])
                    for hotspot in attribution.get("hotspots", []):
                        installed_path = Path(hotspot["path"])
                        mapped = None
                        if spec.adapter.get("module_file"):
                            if installed_path.name == Path(spec.adapter["module_file"]).name:
                                mapped = spec.adapter["module_file"]
                        else:
                            for module in modules:
                                prefix = Path(*module.split("."))
                                try:
                                    suffix = installed_path.relative_to(prefix)
                                except ValueError:
                                    continue
                                mapped = (Path(spec.import_root) / prefix / suffix).as_posix()
                                break
                        hotspot["source_path"] = mapped
        results.append({"id": item["id"], "role": item["role"], "result": observed,
                        "samples_ns": samples_ns[:samples], "peak_rss_bytes": int(statistics.median(rss)),
                        "peak_rss_samples": rss, "native_timed_calls": native_calls,
                        **({"profile": attribution} if profile else {})})
    evidence = {"results": results}
    evidence["workloads"] = value
    evidence["workload_hash"] = workload_hash(value)
    return evidence


def execute_paired_workloads(spec, manifest, candidate_site, *, samples=9, reference_site=None):
    """Collect fresh reference/candidate processes in alternating order."""
    if samples != 9:
        raise ValueError("final project comparison requires exactly nine alternating process pairs")
    reference = {"workloads": validate_workloads(manifest), "results": []}
    candidate = {"workloads": validate_workloads(manifest), "results": []}
    ref_rows = {item["id"]: {"samples_ns": [], "peak_rss_samples": [], "native_timed_calls": []}
                for item in manifest["workloads"]}
    cand_rows = {item["id"]: {"samples_ns": [], "peak_rss_samples": [], "native_timed_calls": []}
                 for item in manifest["workloads"]}
    results_by_id = {item["id"]: {"reference": None, "candidate": None} for item in manifest["workloads"]}
    for sample_index in range(samples):
        if sample_index % 2 == 0:
            before = execute_workloads(spec, manifest, "reference", samples=1,
                                       package_root_override=reference_site)
            after = execute_workloads(spec, manifest, "candidate", samples=1,
                                      package_root_override=candidate_site)
        else:
            after = execute_workloads(spec, manifest, "candidate", samples=1,
                                      package_root_override=candidate_site)
            before = execute_workloads(spec, manifest, "reference", samples=1,
                                       package_root_override=reference_site)
        for row in before["results"]:
            target = ref_rows[row["id"]]
            target["samples_ns"].extend(row["samples_ns"])
            target["peak_rss_samples"].extend(row["peak_rss_samples"])
            target["native_timed_calls"].extend(row["native_timed_calls"])
            results_by_id[row["id"]]["reference"] = row["result"]
        for row in after["results"]:
            target = cand_rows[row["id"]]
            target["samples_ns"].extend(row["samples_ns"])
            target["peak_rss_samples"].extend(row["peak_rss_samples"])
            target["native_timed_calls"].extend(row["native_timed_calls"])
            results_by_id[row["id"]]["candidate"] = row["result"]
    for item in manifest["workloads"]:
        identifier = item["id"]
        for rows, values in ((reference["results"], ref_rows), (candidate["results"], cand_rows)):
            sample = values[identifier]
            result = results_by_id[identifier]["reference" if rows is reference["results"] else "candidate"]
            rss = sample["peak_rss_samples"]
            rows.append({"id": identifier, "role": item["role"], "result": result,
                         "samples_ns": sample["samples_ns"], "peak_rss_bytes": int(statistics.median(rss)),
                         "peak_rss_samples": rss, "native_timed_calls": sample["native_timed_calls"]})
    for record in (reference, candidate):
        record["workload_hash"] = workload_hash(manifest)
    return reference, candidate
