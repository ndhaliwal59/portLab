"""Reference profiling, measured discovery plans, and discovery evidence."""
from __future__ import annotations

import hashlib
import json
import platform
import sys
import time
from pathlib import Path
import shutil

from .project_analysis import (
    ProjectProfiler,
    execute_workloads,
    research_profile as make_research_profile,
    save_workloads,
    discover_candidates,
    workload_hash,
)
from .project_analysis import (
    DISCOVERY_QUICK_CAPTURE_SECONDS,
    DISCOVERY_QUICK_CAPTURE_MIN_SAMPLES,
    DISCOVERY_EXECUTION_VERSION,
)
from .runtime import ROOT, dump
from .discovery import (
    SCHEMA as DISCOVERY_SCHEMA,
    DISCOVERY_EVIDENCE_VERSION,
    add_sampled_inventory,
    build_plan,
)
from .project_build import BuildBlocker
from .source_identity import PROFILE_EVIDENCE_VERSION, profile_metadata, python_identity
from . import project_checks


def _profile_reference_workloads(spec, config, manifest):
    """Persist unprofiled per-workload timings plus source-mapped attribution."""
    from .project_analysis import validate_workloads
    manifest = validate_workloads(manifest)
    _, digest = save_workloads(spec, manifest)
    baseline_record, reference_site, reference_wheel = project_checks._reference_baseline_for_attribution(spec, config)
    evidence = project_checks._evidence_root(spec)
    # Automatic selection profiles both the configured and selected mixes on
    # retry. Keep each receipt separate from the frozen acceptance baseline.
    path = evidence / "workload-attribution" / f"{digest}.json"
    cached = json.loads(path.read_text()) if path.is_file() else {}
    minimum_batch_seconds = config.get("performance", {}).get("sample_seconds", .25)
    identity = (cached.get("source_hash"), cached.get("configuration_hash"),
                cached.get("environment_lock_hash"), cached.get("reference_wheel_sha256"),
                cached.get("workload_hash"), cached.get("benchmark_runner_hash"),
                cached.get("profile_evidence_version"), cached.get("python"),
                cached.get("minimum_batch_seconds"))
    expected = (spec.source_hash, spec.configuration_hash,
                (spec.environment_lock or {}).get("sha256"), reference_wheel["sha256"], digest,
                project_checks._benchmark_runner_hash(), PROFILE_EVIDENCE_VERSION, python_identity(), minimum_batch_seconds)
    complete = (identity == expected and len(cached.get("results", [])) == len(manifest["workloads"]) and
                all(isinstance(row.get("profile"), dict) for row in cached["results"]))
    if not complete:
        cached = execute_workloads(spec, manifest, "reference", package_root_override=reference_site,
                                   profile=True, minimum_batch_seconds=minimum_batch_seconds)
        cached.update(source_hash=spec.source_hash, configuration_hash=spec.configuration_hash,
                      environment_lock_hash=(spec.environment_lock or {}).get("sha256"),
                      reference_wheel_sha256=reference_wheel["sha256"],
                      benchmark_runner_hash=project_checks._benchmark_runner_hash(),
                      profile_evidence_version=PROFILE_EVIDENCE_VERSION,
                      python=python_identity(),
                      minimum_batch_seconds=minimum_batch_seconds,
                      reference_baseline_passed=(baseline_record.get("result") or {}).get("passed"))
        dump(path, cached)
    return cached


def _discovery_measurement_host():
    # Timing checkpoints can resume on this machine, but must not follow a
    # collected project onto a different VM with different CPU performance.
    identity = {"node": platform.node(), "machine": platform.machine()}
    try:
        identity["boot"] = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        pass
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def _profile_discovery_workloads(spec, config):
    """Collect discovery-only workload timing and bounded monitoring evidence."""
    from .project_workloads import (
        derive_discovery_workloads,
        order_screening_candidates,
        screen_workload_candidates,
    )
    from .project_analysis import validate_workloads
    discovered = derive_discovery_workloads(spec)
    evidence_root = project_checks._evidence_root(spec)
    manifest = validate_workloads(discovered["manifest"])
    batches = order_screening_candidates(manifest["workloads"])
    manifest = validate_workloads({"schema_version": 1,
                                  "workloads": batches["initial"] + batches["repair"]})
    baseline_record, reference_site, reference_wheel = project_checks._reference_baseline_for_attribution(spec, config)
    screened = screen_workload_candidates(spec,
        [{"workload": item} for item in manifest["workloads"]], reference_site,
        evidence_path=evidence_root / "discovery-workload-selection.json")
    manifest = validate_workloads({"schema_version": 1,
                                  "workloads": [row["workload"] for row in screened]})
    manifest_path = evidence_root / "discovery-workloads.json"
    dump(manifest_path, manifest)
    provenance = {row["id"]: row for row in discovered["provenance"]}
    digest = workload_hash(manifest)
    path = evidence_root / "discovery-profile.json"
    profiling_policy = {
        "version": "uniform-quick-discovery-v1",
        "workers": 3,
        "tier": "quick",
        "timing_samples": 1,
        "timing_calibration_floor_seconds": 0.02,
        "py_spy_repetitions": 1,
        "py_spy_capture_seconds": DISCOVERY_QUICK_CAPTURE_SECONDS,
        "py_spy_minimum_samples": DISCOVERY_QUICK_CAPTURE_MIN_SAMPLES,
        "py_spy_retry_seconds": [2.1, 8.1],
        "coverage_note": ("Every discovery workload receives the same one-sample timing, cProfile "
            "attribution, call-edge/type evidence, and short native py-spy capture. These measurements "
            "rank candidates; final paired benchmarks remain the performance acceptance gate.")}
    expected = {"schema": "discovery-evidence-v4", "discovery_evidence_version": DISCOVERY_EVIDENCE_VERSION,
        "source_hash": spec.source_hash,
        "configuration_hash": spec.configuration_hash,
        "environment_lock_hash": (spec.environment_lock or {}).get("sha256"),
        "reference_wheel_sha256": reference_wheel["sha256"],
        "workload_hash": digest, "python": python_identity(),
        "measurement_host": _discovery_measurement_host(),
        "benchmark_runner_hash": project_checks._benchmark_runner_hash(),
        "execution_runner_hash": hashlib.sha256(Path(__file__).with_name("project_analysis.py").read_bytes()).hexdigest(),
        "execution_policy": {"version": DISCOVERY_EXECUTION_VERSION,
            **profiling_policy},
        "py_spy_binary_sha256": hashlib.sha256((ROOT / ".toolchain/py-spy/py-spy").read_bytes()).hexdigest()
            if (ROOT / ".toolchain/py-spy/py-spy").is_file() else None}
    cached = json.loads(path.read_text()) if path.is_file() else {}
    if any(cached.get(key) != value for key, value in expected.items()) or not cached.get("complete"):
        checkpoint_root = evidence_root / "discovery-profiles"
        identity = {key: value for key, value in expected.items() if key != "workload_hash"}
        measured = execute_workloads(spec, manifest, "reference", samples=1,
            package_root_override=reference_site, timing_mode="discovery", profile=True,
            discovery_profile=True,
            workload_path=manifest_path,
            checkpoint_dir=checkpoint_root / "quick",
            checkpoint_identity={**identity, "tier": "quick"}, parallel_workers=3,
            discovery_tier="quick")
        measured_rows = measured.get("results", [])
        module_paths = [str(name).replace(".", "/") for name in
                        ((spec.adapter or {}).get("modules") or [])]
        unresolved_ids = []
        spy_installed = expected["py_spy_binary_sha256"] is not None
        for item in measured_rows:
            profiler_rows = ((item.get("profile") or {}).get("hotspots") or [])
            profiler_saw_library_python = any(any(path in str(row.get("path", ""))
                for path in module_paths) for row in profiler_rows)
            spy = ((item.get("discovery_profile") or {}).get("py_spy") or {})
            spy_functions = spy.get("repetitions", [{}])[0].get("python_function_samples", {}) if spy.get("repetitions") else {}
            if profiler_saw_library_python and not spy_functions and spy_installed:
                unresolved_ids.append(item.get("id"))
        if unresolved_ids:
            retry_manifest = {**manifest, "workloads": [row for row in manifest["workloads"]
                                                          if row["id"] in unresolved_ids]}
            retry_path = evidence_root / "discovery-workloads-attribution-retry.json"
            dump(retry_path, retry_manifest)
            retry = execute_workloads(spec, retry_manifest, "reference", samples=1,
                package_root_override=reference_site, timing_mode="discovery", profile=True,
                discovery_profile=True, workload_path=retry_path,
                checkpoint_dir=checkpoint_root / "attribution-retry",
                checkpoint_identity={**identity, "tier": "quick", "attribution_retry": 1},
                parallel_workers=1, discovery_tier="quick", require_primary=False)
            retry_by_id = {row.get("id"): row for row in retry.get("results", [])}
            retry_history = {}
            replaced_rows = []
            for item in measured_rows:
                replacement = retry_by_id.get(item.get("id"))
                if replacement is None:
                    replaced_rows.append(item)
                else:
                    retry_history[item["id"]] = {"initial": item.get("discovery_profile"),
                        "retry": replacement.get("discovery_profile"), "attempts": 2}
                    replaced_rows.append(replacement)
            measured_rows = replaced_rows
            measured["results"] = measured_rows
        else:
            retry_history = {}
        result = {"results": [{**row, "sampling_tier": "quick"} for row in measured_rows],
                  "workloads": manifest["workloads"], "workload_hash": digest,
                  "sampling_retry_history": retry_history}
        rows = []
        for item in result.get("results", []):
            row = {key: item.get(key) for key in ("id", "role", "samples_ns", "timing_target_met",
                "timing_batch_sizes", "timing_calibration_seconds",
                "discovery_observation_seconds",
                "timing_calibration_api_invocations", "timing_api_invocations",
                "capture_api_invocations", "api_invocation_counts", "benchmark_process_seconds",
                "discovery_profile", "profile", "sampling_tier")}
            row["weight"] = provenance.get(item["id"], {}).get("importance_weight", 1.0)
            row["source"] = provenance.get(item["id"], {}).get("source")
            row["source_kind"] = provenance.get(item["id"], {}).get("source_kind")
            row["sources"] = provenance.get(item["id"], {}).get("sources", [])
            rows.append(row)
        coverage = {"policy": profiling_policy["version"],
            "workers": measured.get("profiling_workers", 1),
            "workloads_extracted": len(discovered["manifest"]["workloads"]),
            "workloads_rejected_before_profiling": len(discovered["manifest"]["workloads"]) - len(manifest["workloads"]),
            "selection_evidence": "runs/bundle/discovery-workload-selection.json",
            "workloads_total": len(manifest["workloads"]),
            "workloads_quick": len(measured_rows),
            "measurement_seconds": sum(
                float(row.get("benchmark_process_seconds", 0) or 0) for row in measured_rows),
            "timing_api_invocations": sum(
                int(row.get("timing_api_invocations", 0) or 0) for row in measured_rows),
            "capture_api_invocations": sum(
                int(row.get("capture_api_invocations", 0) or 0) for row in measured_rows),
            "calibration_api_invocations": sum(
                int(row.get("timing_calibration_api_invocations", 0) or 0) for row in measured_rows),
            "api_invocations_total": sum(
                sum(int(count or 0) for count in (row.get("api_invocation_counts") or {}).values()) +
                int(row.get("capture_api_invocations", 0) or 0) for row in measured_rows),
            "coverage_note": profiling_policy["coverage_note"]}
        cached = {**expected, "profiling_coverage": coverage, "complete": bool(rows) and all(
            row.get("timing_target_met") is True and
            isinstance(row.get("profile"), dict)
            for row in rows),
            "results": rows, "provenance": discovered["provenance"],
            "workloads": manifest["workloads"],
            "unavailable_sources": discovered["unavailable_sources"],
            "reference_baseline_passed": (baseline_record.get("result") or {}).get("passed")}
        cached["fingerprint"] = hashlib.sha256(json.dumps(cached, sort_keys=True,
            separators=(",", ":"), default=str).encode()).hexdigest()
        dump(path, cached)
    return cached


def _workload_call_key(row):
    """Stable public-call identity shared by discovery and frozen manifests."""
    return (row.get("module"), row.get("function"),
        json.dumps(row.get("args", []), sort_keys=True, separators=(",", ":")),
        json.dumps(row.get("kwargs", {}), sort_keys=True, separators=(",", ":")),
        json.dumps(row.get("scenario"), sort_keys=True, separators=(",", ":")))


def _workload_attribution_summary(evidence):
    """Keep measurements needed for per-workload estimates without duplicating outputs."""
    return {"workload_hash": evidence.get("workload_hash"),
        "profiling_coverage": evidence.get("profiling_coverage"),
        "reference_wheel_sha256": evidence.get("reference_wheel_sha256"),
        "source_hash": evidence.get("source_hash"),
        "configuration_hash": evidence.get("configuration_hash"),
        "environment_lock_hash": evidence.get("environment_lock_hash"),
        "results": [{key: row.get(key) for key in
                     ("id", "role", "samples_ns", "native_timed_calls", "profile",
                      "discovery_profile", "timing_target_met", "timing_batch_sizes")}
                    for row in evidence.get("results", [])]}


def _attach_workload_attribution(profile, evidence):
    profile["workload_attribution"] = _workload_attribution_summary(evidence)
    return profile


def profile_project(spec, config, *, discovery_only=False):
    """Run the untouched complete test suite and record every reported hotspot."""
    if spec.contract and spec.environment_lock is None:
        blocker = {"stage": "environment", "code": "dependency-lock-missing",
                   "reason": "project test dependencies have not been prepared",
                   "remedy": "run prepare with --resolve-dependencies before profiling"}
        report = {"project_id": spec.id, "source_hash": spec.source_hash,
                  "configuration_hash": spec.configuration_hash,
                  "reference": {"passed": False, "blocker": blocker},
                  "inventory": {"opportunities": [], "allocation_sites": [], "stop": True,
                                "reason": blocker["reason"]}, "test_dependencies": None}
        report.update(profile_metadata("suite"))
        dump(project_checks._evidence_root(spec) / "reference-profile.json", report)
        dump(project_checks._evidence_root(spec) / "research-profile.json", {
            "source_hash": spec.source_hash, "configuration_hash": spec.configuration_hash,
            "baseline_passed": False, "hotspots": [], "allocation_sites": [],
            "hotspot_count": 0, "allocation_site_count": 0, "stop": True,
            "stop_reason": blocker["reason"], **profile_metadata("suite")})
        return {"passed": False, "blocker": blocker, "source_hash": spec.source_hash,
                "hotspots": 0, "allocation_sites": 0, "stop": True,
                "reason": blocker["reason"], "evidence": "runs/bundle/reference-profile.json"}
    profiler = ProjectProfiler(spec, config["limits"]["command_timeout"],
                               config["limits"]["output_chars"])
    reference = profiler.baseline(aggregate_profile=True) if discovery_only else profiler.baseline()
    wheel = reference.get("reference_wheel")
    if reference.get("correctness_passed") and wheel:
        dump(project_checks._evidence_root(spec) / "project-baseline.json", {
            "project_id": spec.id, "source_hash": spec.source_hash,
            "configuration_hash": spec.configuration_hash,
            "environment_lock_hash": (spec.environment_lock or {}).get("sha256"),
            "result": {"passed": True, "reference_wheel": wheel,
                       "count": (reference.get("baseline_test_run") or {}).get("count"),
                       "output": (reference.get("baseline_test_run") or {}).get("output", "")}})
    compact = make_research_profile(spec, reference)
    if spec.workload and reference.get("passed"):
        try:
            from .project_analysis import validate_workloads
            manifest = validate_workloads(json.loads((Path(spec.root) / spec.workload).read_text()))
            compact = _attach_workload_attribution(
                compact, _profile_reference_workloads(spec, config, manifest))
        except (BuildBlocker, RuntimeError, ValueError) as error:
            compact["workload_profile_blocker"] = getattr(error, "blocker", {
                "stage": "workload-profile", "code": "workload-attribution-failed",
                "reason": str(error), "remedy": "resolve the workload profiling blocker"})
    inventory = {"opportunities": compact["hotspots"],
                 "allocation_sites": compact["allocation_sites"],
                 "stop": compact["stop"], "reason": compact["stop_reason"]}
    report = {"project_id": spec.id, "source_hash": spec.source_hash,
              "configuration_hash": spec.configuration_hash,
              "workload_hash": getattr(spec, "workload_hash", None),
              "reference": reference, "inventory": inventory,
              "test_dependencies": profiler.dependency_report}
    report.update(profile_metadata("suite"))
    compact.update({key: report[key] for key in (
        "profile_scope", "python", "profiler_limits", "profile_evidence_version",
        "instrumentation_mode")
        if key in report})
    dump(project_checks._evidence_root(spec) / "reference-profile.json", report)
    dump(project_checks._evidence_root(spec) / "research-profile.json", compact)
    return {"passed": reference["passed"], "pytest_exit": reference.get("pytest_exit"),
            "source_hash": spec.source_hash, "hotspots": compact["hotspot_count"],
            "allocation_sites": compact["allocation_site_count"],
            "stop": inventory["stop"], "reason": inventory.get("reason"),
            "evidence": "runs/bundle/reference-profile.json"}


def _research_plan_binding_matches(recorded, expected, plan_hash):
    if not isinstance(recorded, dict):
        return False
    identity = {key: value for key, value in recorded.items() if key != "plan_hash"}
    return identity == expected and recorded.get("plan_hash") == plan_hash


def _discovery_complete_payload(plan, source_hash):
    """Terminal payload after ranked operation-task discovery."""
    tasks = list(plan.get("tasks") or [])
    return {"source_hash": source_hash, "decision_state": plan.get("decision_state"),
            "task_count": len(tasks), "tasks": tasks,
            "summary": plan.get("summary"),
            "selection": plan.get("selection"),
            "profiling_coverage": plan.get("profiling_coverage"),
            "evidence_limitations": plan.get("evidence_limitations"),
            "sampling_attribution": plan.get("sampling_attribution"),
            "stop_reason": "discovery-only run",
            "evidence": {"plan": "runs/bundle/research-plan.json",
                         "profile": "runs/bundle/reference-profile.json"}}


def _terminal_no_worthwhile_payload(profile, plan, source_hash, frozen_hash, manifest):
    """Build the terminal result when discovery finds no writer-worthy primary work."""
    discovery_stop = plan.get("schema") == DISCOVERY_SCHEMA and plan.get("decision_state") in {
        "no-measured-primary-work"}
    if not discovery_stop:
        return None
    remaining = plan.get("opportunities") or []
    return {"source_hash": source_hash, "workload_hash": frozen_hash,
        "workloads": manifest, "remaining_hotspots": remaining,
        "reason": plan.get("stop_reason") or "no source-backed library CPU was recorded",
        "decision_state": plan.get("decision_state"),
        "evidence": {"profile": "runs/bundle/reference-profile.json",
                     "plan": "runs/bundle/research-plan.json",
                     "workload_baseline": "runs/bundle/workload-baseline.json"}}


def _ensure_discovery_plan(spec, profile, evidence, store, run_id, plan_binding,
                           discovery_evidence=None, calibration=None, *, discovery_only=False,
                           planning_manifest=None):
    """Write or reuse the current fingerprint-bound discovery plan."""
    from .project_analysis import validate_workloads
    project_root = Path(spec.root)
    if not getattr(spec, "workload", None) and not discovery_only:
        return None, {"state": "blocked", "payload": {"blockers": ["select workloads before discovery"],
            "blocker": {"stage": "discovery", "code": "workloads-missing",
                        "reason": "discovery profiles the selected workloads",
                        "remedy": "select a workload manifest before acceleration"}}}
    manifest_path = evidence / "discovery-workloads.json" if discovery_only else project_root / spec.workload
    manifest = validate_workloads(json.loads(manifest_path.read_text())) if manifest_path.is_file() else None
    plan_path = evidence / "research-plan.json"
    plan_binding_path = evidence / "research-plan-binding.json"
    existing = None
    if plan_path.is_file():
        recorded = json.loads(plan_binding_path.read_text()) if plan_binding_path.is_file() else None
        expected_hash = hashlib.sha256(plan_path.read_bytes()).hexdigest()
        plan = json.loads(plan_path.read_text())
        if (plan.get("schema") == DISCOVERY_SCHEMA and
                plan.get("profile_hash") == plan_binding.get("profile_hash") and
                _research_plan_binding_matches(recorded, plan_binding, expected_hash)):
            existing = plan
        else:
            stale_hash = expected_hash[:12]
            stale_plan = plan_path.with_name(f"research-plan-stale-{stale_hash}.json")
            if not stale_plan.exists():
                shutil.move(plan_path, stale_plan)
            else:
                plan_path.unlink()
            if plan_binding_path.exists():
                plan_binding_path.unlink()
    if existing is None:
        ranking_started = time.perf_counter()
        print("portlab: ranking discovery evidence", file=sys.stderr, flush=True)
        discovery_manifest_path = evidence / "discovery-workloads.json"
        if (discovery_evidence or {}).get("complete") is False and (discovery_evidence or {}).get("reason"):
            reason = str(discovery_evidence["reason"])[:800]
            return None, {"state": "blocked", "payload": {"blockers": [reason],
                "blocker": {"stage": "discovery", "code": "discovery-profile-failed",
                            "reason": reason,
                            "remedy": "collect complete discovery workload profiles"},
                **({"failure_frames": discovery_evidence["failure_frames"]}
                   if discovery_evidence.get("failure_frames") else {})}}
        if not discovery_manifest_path.is_file():
            return None, {"state": "blocked", "payload": {"blockers": [
                "discovery-only workload manifest is missing"],
                "blocker": {"stage": "discovery", "code": "discovery-workloads-missing",
                    "reason": "discovery-only workload manifest is missing",
                    "remedy": "derive and profile the safe discovery workload set"}}}
        discovery_manifest = planning_manifest or validate_workloads(json.loads(discovery_manifest_path.read_text()))
        inventory_profile = dict(profile)
        inventory_profile["workload_attribution"] = discovery_evidence or {}
        inventory = discover_candidates(spec, inventory_profile, discovery_manifest,
                                        project_root / spec.reference)
        if inventory.get("decision_state") == "blocked":
            return None, {"state": "blocked", "payload": {"blockers": [inventory["blocker"]["reason"]],
                "blocker": inventory["blocker"], "plan": inventory}}
        workload_evidence = dict(discovery_evidence or {})
        inventory = add_sampled_inventory(spec, inventory, workload_evidence,
                                           project_root / spec.reference)
        workload_evidence["workloads"] = [
            {"id": row.get("id"), "role": row.get("role"),
             "weight": row.get("weight", 1.0)} for row in workload_evidence.get("results", [])]
        workload_evidence["environment_fingerprint"] = workload_evidence.get("environment_fingerprint") or hashlib.sha256(
            json.dumps({"python": workload_evidence.get("python"),
                        "environment_lock_hash": workload_evidence.get("environment_lock_hash")},
                       sort_keys=True).encode()).hexdigest()
        plan = build_plan(spec, inventory, workload_evidence, calibration=calibration,
            dependency_fingerprint=(spec.environment_lock or {}).get("sha256") or spec.configuration_hash,
            code_fingerprint=spec.source_hash)
        plan["attribution_diagnostics"] = list(inventory.get("attribution_diagnostics") or [])
        print(f"portlab: discovery completed in {time.perf_counter() - ranking_started:.3f}s; "
              f"{len(inventory.get('opportunities', []))} functions, "
              f"{len(plan.get('tasks', []))} operation tasks",
              file=sys.stderr, flush=True)
        plan["function_inventory"] = inventory.get("opportunities", [])
        plan["profile_hash"] = plan_binding.get("profile_hash")
        if plan.get("decision_state") == "blocked":
            return None, {"state": "blocked", "payload": {"blockers": [plan["blocker"]["reason"]],
                "blocker": plan["blocker"], "plan": plan}}
        dump(plan_path, plan)
        dump(plan_binding_path, {**plan_binding,
            "plan_hash": hashlib.sha256(plan_path.read_bytes()).hexdigest()})
        store.event(run_id, "research_plan", plan)
    return (plan, manifest), None


def _discovery_evidence_key(identity):
    return hashlib.sha256(identity.encode()).hexdigest()[:20]


def _write_discovery_prompt_evidence(bundle, opportunities, plan):
    """Keep detailed discovery evidence readable without repeating it in prompts."""
    root = Path(bundle) / "discovery-evidence"
    index = {"members": {}, "tasks": {}}
    for member in opportunities:
        key = _discovery_evidence_key(member["id"])
        directory = root / "members" / key
        workload_files = []
        workload_hashes = {}
        workloads = member.get("workloads", [])
        for offset in range(0, len(workloads), 50):
            name = f"workloads-{offset // 50 + 1}.json"
            dump(directory / name, workloads[offset:offset + 50])
            workload_files.append(name)
            workload_hashes[name] = hashlib.sha256((directory / name).read_bytes()).hexdigest()
        dump(directory / "index.json", {**{k: v for k, v in member.items() if k != "workloads"},
            "workload_files": workload_files, "workload_file_sha256": workload_hashes})
        index["members"][member["id"]] = f"members/{key}/index.json"
    for task in plan.get("tasks", []):
        key = _discovery_evidence_key(task["id"])
        directory = root / "tasks" / key
        dump(directory / "index.json", task)
        index["tasks"][task["id"]] = f"tasks/{key}/index.json"
    dump(root / "index.json", index)


def _writer_prompt_context(project_metadata, opportunities, plan, *, bundle=None):
    """Keep writer-relevant evidence while representing each hotspot once."""
    prompt_opportunities = []
    for opportunity in opportunities:
        compact = {key: value for key, value in opportunity.items()
            if key not in {"test_node_ids", "test_node_ids_sha256", "contributors",
                           "profile_sample_lines", "writer_selected"}}
        if len(compact.get("workloads", [])) > 5:
            compact["workload_count"] = len(compact.pop("workloads"))
            evidence_file = ("runs/bundle/discovery-evidence/members/" +
                _discovery_evidence_key(opportunity["id"]) + "/index.json")
            compact["evidence_file"] = evidence_file
            if bundle is not None:
                artifact = Path(bundle) / "discovery-evidence/members" / _discovery_evidence_key(opportunity["id"]) / "index.json"
                compact["evidence_sha256"] = hashlib.sha256(artifact.read_bytes()).hexdigest()
        prompt_opportunities.append(compact)
    module_tasks = []
    for task in plan.get("tasks") or []:
        compact = dict(task)
        if len(compact.get("call_edges", [])) > 80:
            compact["call_edge_count"] = len(compact["call_edges"])
            compact["call_edges"] = compact["call_edges"][:80]
        module_tasks.append(compact)
    compact_project = dict(project_metadata)
    lock = compact_project.get("environment_lock")
    if isinstance(lock, dict) and isinstance(lock.get("artifacts"), list):
        compact_project["environment_lock"] = {key: value for key, value in lock.items()
                                                 if key != "artifacts"}
        compact_project["environment_lock"]["artifact_count"] = len(lock["artifacts"])
    return compact_project, prompt_opportunities, module_tasks


def _automatic_mix_calibration_blocker(automatic_mix, discovery, calibration):
    """Require toolchain-matched cost calibration before automatic mix selection."""
    if not automatic_mix or not isinstance(discovery, dict) or not discovery.get("complete"):
        return None
    if isinstance(calibration, dict) and calibration.get("complete"):
        return None
    reason = calibration.get("reason") if isinstance(calibration, dict) else None
    return {"blocker": {"stage": "workload-selection",
        "code": "automatic-workload-calibration-incomplete",
        "reason": str(reason or "toolchain-image-fingerprint-missing"),
        "remedy": "complete reference workload calibration before selecting an automatic workload mix"}}
