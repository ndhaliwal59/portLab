"""Source-independent profiling, workload validation, and acceptance gates."""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import statistics
import json
import subprocess

from .performance import interval, ratios
from .runtime import ROOT, clean_env, dump
from .sandbox import sandbox_for


WORKLOADS = {"schema_version": 1, "workloads": []}
_IMPORT = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$")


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
        if type(per_call) is not int or per_call < 0 or per_call > 1000:
            raise ValueError("native_calls_per_call must be an integer from 0 to 1000")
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
        cases.append({"id": identifier, "role": role, "speedup": speedup,
                      "speedup_ci95": speedup_ci, "runtime_improvement": 1 - 1 / speedup,
                      "reference_peak_rss_bytes": a_rss, "candidate_peak_rss_bytes": b_rss,
                      "memory_improvement": memory_improvement,
                      "memory_improvement_ci95": [1 - 1 / memory_ci[0], 1 - 1 / memory_ci[1]]})
        if role == "primary" and speedup_ci[0] >= 1 / (1 - minimum_improvement):
            accepted_metrics.append({"workload": identifier, "metric": "runtime",
                                     "improvement": 1 - 1 / speedup_ci[0]})
    regressions = [case["id"] for case in cases
                   if case["speedup_ci95"][1] < 1 / (1 + max_regression)]
    return {"passed": bool(accepted_metrics) and not regressions,
            "accepted_metrics": accepted_metrics, "regressions": regressions, "cases": cases,
            "policy": {"minimum_improvement": minimum_improvement,
                       "max_regression": max_regression,
                       "gate_metric": "runtime",
                       "peak_rss_status": "process-level diagnostic; not attributed to a single workload"}}


def rank_hotspots(report, *, stop_threshold=.05):
    rows = report.get("hotspots", [])
    total_cpu = sum(max(0.0, row.get("self_seconds", row.get("cumulative_seconds", 0))) for row in rows)
    opportunities = []
    for row in rows:
        seconds = max(0.0, row.get("self_seconds", row.get("cumulative_seconds", 0)))
        share = min(1.0, max(0.0, seconds / total_cpu)) if total_cpu else 0
        # Amdahl upper bound: assume an unrealistically free native kernel.
        # Researchers must lower the estimate for conversion and API overhead.
        opportunities.append({**row, "profile_share": share,
            "optimistic_end_to_end_return": share,
            "conservative_end_to_end_return": share * .25})
    opportunities.sort(key=lambda row: (-row["conservative_end_to_end_return"],
                                        row["path"], row["line"], row["function"]))
    for index, row in enumerate(opportunities, 1):
        row["rank"] = index
    allocations = sorted(report.get("allocation_sites", []),
                         key=lambda row: (-row["bytes"], row["path"] or "", row["line"]))
    total_allocations = sum(row["bytes"] for row in allocations)
    for row in allocations:
        row["share"] = row["bytes"] / total_allocations if total_allocations else 0
        row["conservative_memory_return"] = row["share"] * .25
    best_cpu = max((row["conservative_end_to_end_return"] for row in opportunities), default=0)
    best_memory = max((row["conservative_memory_return"] for row in allocations), default=0)
    best = max(best_cpu, best_memory)
    return {"opportunities": opportunities, "allocation_sites": allocations,
            "stop": best < stop_threshold,
            "best_conservative_return": best,
            "reason": "best conservative CPU or memory estimate is below the 5% stop threshold" if best < stop_threshold else None,
            "stop_threshold": stop_threshold}


def research_profile(spec, reference):
    """Build a prompt-sized inventory from library code, excluding its tests."""
    adapter = getattr(spec, "adapter", None) or {}
    if adapter.get("module_file"):
        source_paths = {adapter["module_file"]}
        prefixes = ()
    else:
        prefix = (Path(spec.import_root) / spec.package).as_posix().strip(".")
        prefix = prefix.rstrip("/") + "/"
        source_paths, prefixes = set(), (prefix,)
    code_hotspots = [row for row in reference.get("hotspots", [])
                     if row.get("path", "") in source_paths or row.get("path", "").startswith(prefixes)]
    code_allocations = [row for row in reference.get("allocation_sites", [])
                        if (row.get("path") or "") in source_paths or (row.get("path") or "").startswith(prefixes)]
    inventory = rank_hotspots({"hotspots": code_hotspots,
                               "allocation_sites": code_allocations})
    return {
        "source_hash": spec.source_hash,
        "configuration_hash": getattr(spec, "configuration_hash", None),
        "package": spec.package,
        "baseline_passed": reference["passed"],
        "pytest_exit": reference["pytest_exit"],
        "hotspot_count": len(code_hotspots),
        "allocation_site_count": len(code_allocations),
        "best_conservative_return": inventory["best_conservative_return"],
        "stop": inventory["stop"],
        "stop_reason": inventory["reason"],
        "hotspots": inventory["opportunities"][:64],
        "allocation_sites": inventory["allocation_sites"][:64],
        "inventory_truncated": len(code_hotspots) > 64 or len(code_allocations) > 64,
    }


class ProjectProfiler:
    def __init__(self, spec, timeout=900, output_chars=100_000):
        self.spec = spec
        self.root = Path(spec.root)
        self.scratch = ROOT / "runs/project-sandbox" / spec.id
        self.timeout, self.output_chars = timeout, output_chars
        (self.root / "runs").mkdir(parents=True, exist_ok=True)
        python_root = self.root / spec.reference / spec.import_root
        readable = [self.root / spec.reference, self.root / spec.candidate,
                    self.root / "runs", ROOT / "harness", ROOT / ".venv"]
        self.sandbox = sandbox_for(self.root, readable, [], self.scratch)
        dependencies = self.scratch / "deps"
        self.sandbox.env["PYTHONPATH"] = f"{python_root}:{dependencies}:{ROOT}"
        self.dependencies = dependencies
        self.dependency_report = None
        self.sandbox.preflight()

    def _install_test_dependencies(self):
        """Install only declared, wheel-published test requirements outside the jail.

        Resolution happens in the trusted controller before test execution. The
        worker still runs offline, and the controller's locked dependencies are
        constraints so project metadata cannot replace the test/toolchain stack.
        """
        candidates = [self.root / self.spec.reference / "tests/requirements.txt",
                      self.root / self.spec.reference / "test/requirements.txt"]
        requirements = next((path for path in candidates if path.is_file()), None)
        if requirements is None:
            return None
        from packaging.requirements import Requirement
        for line_number, raw in enumerate(requirements.read_text().splitlines(), 1):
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
        argv = [str(ROOT / ".venv/bin/python"), "-P", "-m", "pip", "install",
                "--disable-pip-version-check", "--no-input", "--only-binary=:all:",
                "--no-compile", "--target", str(self.dependencies),
                "--constraint", str(ROOT / "requirements.lock"),
                "--report", str(report), "--requirement", str(requirements)]
        result = subprocess.run(argv, cwd=self.root, env=clean_env(self.root),
                                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                timeout=self.timeout)
        if result.returncode:
            detail = (result.stdout + result.stderr)[-3000:]
            raise RuntimeError("declared project test dependencies could not be installed "
                               "from binary distributions: " + detail)
        resolved = json.loads(report.read_text())
        manifest = {"requirements_sha256": hashlib.sha256(requirements.read_bytes()).hexdigest(),
                    "constraint_sha256": hashlib.sha256((ROOT / "requirements.lock").read_bytes()).hexdigest(),
                    "resolved": sorted({item["metadata"]["name"].lower():
                                        item["metadata"]["version"]
                                        for item in resolved.get("install", [])}.items()),
                    "report_sha256": hashlib.sha256(report.read_bytes()).hexdigest(),
                    "installer": "pip-wheel-only-with-controller-lock-constraints"}
        self.dependency_report = manifest
        return manifest

    def baseline(self):
        if not self.spec.tests:
            raise ValueError("project has no discoverable tests; baseline is blocked until tests are supplied")
        manifest = self._install_test_dependencies()
        if manifest:
            dump(self.root / "runs/bundle/project-test-dependencies.json", manifest)
        return self._run("reference")

    def _run(self, tree):
        python = ROOT / ".venv/bin/python"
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


def execute_workloads(spec, manifest, tree="reference", *, samples=9, package_root_override=None):
    value = validate_workloads(manifest)
    if type(samples) is not int or samples < 1 or samples > 9:
        raise ValueError("project process sample count must be between one and nine")
    path = Path(spec.root) / "runs" / "bundle" / "frozen-workloads.json"
    if not path.is_file() or workload_hash(json.loads(path.read_text())) != workload_hash(value):
        raise ValueError("workloads must be frozen before any candidate run")
    sandbox = ProjectProfiler(spec)
    python = ROOT / ".venv/bin/python"
    results = []
    for item in value["workloads"]:
        single = {"schema_version": 1, "workloads": [item]}
        single_path = sandbox.scratch / f"{tree}-{item['id']}.json"
        dump(single_path, single)
        samples_ns, rss, observed, native_calls = [], [], None, []
        for sample in range(samples):
            package_root = package_root_override or (Path(spec.root) / tree / spec.import_root)
            command = [str(python), "-P", "-m", "harness.project_benchmark", "--package-root",
                       str(package_root), "--workload-file", str(single_path)]
            cwd = package_root_override or (Path(spec.root) / tree)
            extra_env = {"PORTLAB_NATIVE_EXTENSION_IMPORT_NAME":
                         spec.adapter.get("extension_import_name", "")}
            if package_root_override is not None:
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
        results.append({"id": item["id"], "role": item["role"], "result": observed,
                        "samples_ns": samples_ns[:samples], "peak_rss_bytes": int(statistics.median(rss)),
                        "peak_rss_samples": rss, "native_timed_calls": native_calls})
    evidence = {"results": results}
    evidence["workloads"] = value
    evidence["workload_hash"] = workload_hash(value)
    return evidence


def execute_paired_workloads(spec, manifest, candidate_site, *, samples=9):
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
            before = execute_workloads(spec, manifest, "reference", samples=1)
            after = execute_workloads(spec, manifest, "candidate", samples=1,
                                      package_root_override=candidate_site)
        else:
            after = execute_workloads(spec, manifest, "candidate", samples=1,
                                      package_root_override=candidate_site)
            before = execute_workloads(spec, manifest, "reference", samples=1)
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
