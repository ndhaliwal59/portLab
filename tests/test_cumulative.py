import asyncio
import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness import project_analysis as workflow_analysis
from harness import project_checks as workflow_checks
from harness import project_package as workflow_package
from harness import project_review as workflow_review
from harness import project_run_state as workflow_state
from harness import runtime as workflow_runtime
from harness import agent as workflow_agent
from harness import cloud, cumulative, project_analysis
from harness.config import load_config
from harness.git import Git
from harness.llm import FakeClient, fake_response
from harness.projects import approve_project_guide, prepare_project
from harness.store import Store


class ControllerStopped(BaseException):
    pass


def direct(identifier, operation, arg, role="primary", **extra):
    return {"id": identifier, "module": f"demo.{operation}", "function": operation,
            "role": role, "args": [arg], **extra}


def manifest(*rows):
    return {"schema_version": 1, "workloads": list(rows)}


def test_route_evidence_rejects_replay_and_unselected_native_result():
    def observation(operation):
        symbol = f"demo._portlab_native.{operation}"
        return {"protocol": "dispatch-observation-v1", "candidate_extension_entries": 1,
            "candidate_extension_symbols": {symbol: 1}, "possible_upstream_replay": False,
            "result_selection": "native_used",
            "marker_events": [{"event": "native_entry", "operation": operation},
                               {"event": "native_used", "operation": operation}]}
    plan = {"workloads": [{"id": key, "native_required": True} for key in ("encode", "decode")]}
    evidence = {"results": [{"id": key, "route_observations": [observation(key)]}
                             for key in ("encode", "decode")]}
    assert cumulative._route_evidence_failures(evidence, plan, ["encode", "decode"],
        "demo._portlab_native", process_samples=1) == []

    replayed = {**observation("encode"), "possible_upstream_replay": True,
                "result_selection": "declined",
                "marker_events": [{"event": "native_entry", "operation": "encode"},
                                   {"event": "declined", "operation": "encode"},
                                   {"event": "fallback", "operation": "encode"}]}
    evidence["results"][0]["route_observations"] = [replayed]
    failures = cumulative._route_evidence_failures(evidence, plan, ["encode", "decode"],
        "demo._portlab_native", process_samples=1)
    assert failures[0]["code"] == "route-probe-does-not-prove-native-result"
    assert failures[0]["rejected_marker_events"] == [
        {"event": "declined", "operation": "encode"}, {"event": "fallback", "operation": "encode"}]


def test_smoke_requires_native_result_for_targets_and_allows_unported_broad_cases():
    plan = cumulative.validate_workloads(manifest(direct("decode", "decode", 1),
                                                  direct("encode", "encode", 2)))
    extension = "demo._portlab_native"
    symbols = {f"{extension}.decode": 1}
    route = {"protocol": "dispatch-observation-v1", "candidate_extension_entries": 1,
             "candidate_extension_symbols": symbols, "result_selection": "native_used",
             "marker_events": [{"event": "native_used", "operation": "decode"}]}
    rows = []
    for identifier, count in (("decode", 1), ("encode", 0)):
        rows.append({"id": identifier, "result": {"status": "return", "value": identifier},
                     "native_timed_calls": {"delta": count, "expected": 1,
                         "observed_calls_per_invocation": count, "timed_invocations": 1,
                         "extension_loaded": True, "symbols": symbols if count else {}},
                     "route_observations": [route] if count else []})
    evidence = {"results": rows}
    gate, counts, error = cumulative._observed_boundary(evidence, evidence, plan, ["decode"], [],
                                                       extension, targets={"decode"})
    assert error is None and gate["passed"]
    assert counts == {"decode": 1, "encode": 0}

    gate, counts, error = cumulative._observed_boundary(evidence, evidence, plan, ["decode"], [],
                                                       extension, targets={"encode"})
    assert counts is None
    assert error == "target workload encode did not enter native code"


def test_packet_diagnostic_gate_rejects_a_correct_but_slower_port():
    results = {"target": {"outputs_equivalent": True, "median_speedup": 1.01,
                          "speedup_pairs": [1.02, 1.00, 1.01]}}
    assert not cumulative._packet_diagnostic_gate(results, "target", [])
    results["target"] = {"outputs_equivalent": True, "median_speedup": 1.04,
                         "speedup_pairs": [1.04, .88, 1.04]}
    assert not cumulative._packet_diagnostic_gate(results, "target", [])


def test_packet_diagnosis_uses_measured_work_instead_of_alphabetical_exception_case():
    measured = {"IDNAError": {"samples_ns": [10, 12, 11]},
                "decode": {"samples_ns": [250, 270, 260]},
                "fallback": {"samples_ns": [1000]}}
    packet = {"case_ids": list(measured), "target_cases": [],
              "diagnostic_case_ids": cumulative._diagnostic_case_order(measured, measured)}
    rows = {key: {"id": key, "role": "regression" if key == "fallback" else "primary"}
            for key in measured}
    assert cumulative._packet_diagnostic_cases(packet, rows) == (["decode", "fallback"], "decode")
    packet["target_cases"] = ["IDNAError"]
    assert cumulative._packet_diagnostic_cases(packet, rows) == (["IDNAError", "fallback"], "IDNAError")


def test_diagnostic_nomination_uses_weighted_frozen_median_with_stable_ties():
    measured = {"slow-outlier": {"samples_ns": [1, 1, 10000]},
                "weighted": {"samples_ns": [10], "weight": 4},
                "b": {"samples_ns": [20]}, "a": {"samples_ns": [20]}, "missing": {}}
    assert cumulative._diagnostic_case_order(measured, measured) == [
        "weighted", "a", "b", "slow-outlier", "missing"]


def test_packet_submission_identifies_out_of_scope_member_before_writer_exits():
    submission = {"implemented_member_ids": ["assigned", "outside"],
                  "native_entry_points": ["decode"]}
    with pytest.raises(ValueError, match=r'retry submit_result: \["outside"\]'):
        cumulative._packet_submission_members(["assigned"], submission)
    submission["implemented_member_ids"] = ["assigned"]
    assert cumulative._packet_submission_members(["assigned"], submission) == (["assigned"], [])


@pytest.mark.parametrize("entries", [None, [], ["other._portlab_native.fast"], ["fast()"], [1]])
def test_repair_requires_explicit_native_entries_from_its_extension(entries):
    with pytest.raises(ValueError, match="repair"):
        cumulative._repair_entry_points(["retained"], entries, "demo._portlab_native")


def test_target_reuses_normalized_broad_case_without_changing_mix(tmp_path):
    path = tmp_path / "target.json"
    workflow_runtime.dump(path, manifest(direct("target", "first", 2, consume_result=False)))
    targets, digest = cumulative.read_targets(path)
    assert digest == workflow_analysis.workload_hash(targets)
    broad = manifest(direct("first", "first", 2), direct("second", "second", 3))
    merged, primary_ids, aliases = cumulative.merge_workloads(broad, targets)
    assert merged == cumulative.validate_workloads(broad)
    assert primary_ids == ["first", "second"]
    assert aliases == {"target": "first"}
    workflow_runtime.dump(path, manifest(direct("first", "first", 2), direct("bad", "first", 3, "regression")))
    with pytest.raises(ValueError, match="primary API"):
        cumulative.read_targets(path)


def test_construct_array_parse_target_accepts_bounded_public_scenario():
    path = Path(__file__).parent / "fixtures/construct/target-workload.json"
    targets, digest = cumulative.read_targets(path)
    row = targets["workloads"][0]
    assert digest == workflow_analysis.workload_hash(targets)
    assert row["id"] == "public-array-parse-4096-int32ul"
    assert row["module"] == "construct.core" and row["function"] == "parse"
    assert row["scenario"]["kind"] == "operations"


def test_target_rejects_legacy_executable_scenario(tmp_path):
    path = tmp_path / "target.json"
    row = direct("unsafe", "run", None, scenario={
        "module": "construct.helpers", "setup": "setup", "run": "run", "observe": "observe"})
    workflow_runtime.dump(path, manifest(row))
    with pytest.raises(ValueError, match="validated operations"):
        cumulative.read_targets(path)


def test_pinned_target_upload_rejects_modified_manifest(tmp_path, monkeypatch):
    job_id = "0123456789ab"
    job = cloud._job_root(job_id, tmp_path)
    path = job / "target-workload.json"
    workflow_runtime.dump(path, manifest(direct("target", "first", 2)))
    _, digest = cumulative.read_targets(path)
    transfers = []
    monkeypatch.setattr(cloud, "_transfer", lambda _, local, remote, **kwargs: transfers.append((local, remote)))
    record = {"job_id": job_id, "target": "demo", "workflow": "cumulative-v1", "target_workload_hash": digest}
    request = cloud._upload_job_request(record, tmp_path)
    assert request["workflow"] == "cumulative-v1" and request["target_workload_hash"] == digest
    assert transfers == [(path, f"/var/lib/portlab/jobs/{job_id}/target-workload.json"),
                         (job / "request.json", f"/var/lib/portlab/jobs/{job_id}/request.json")]
    workflow_runtime.dump(path, manifest(direct("target", "first", 3)))
    with pytest.raises(ValueError, match="pinned target workload changed"):
        cloud._upload_job_request(record, tmp_path)


def test_discovery_reuses_known_call_and_profiles_novel_target(tmp_path, monkeypatch):
    from harness.project_analysis import validate_workloads

    spec = SimpleNamespace(root=str(tmp_path), source_hash="source", configuration_hash="configuration",
                           contract={"imports": {"modules": ["demo"]}})
    broad = validate_workloads(manifest(direct("broad", "first", 10)))
    other = validate_workloads(manifest(direct("other", "first", 20)))["workloads"][0]
    targets = validate_workloads(manifest(direct("old", "first", 20), direct("new", "second", 40)))
    path = tmp_path / "runs/bundle/discovery-profile.json"
    evidence = {"results": [{"id": "broad", "samples_ns": [10]}], "measurement_host": "local"}
    workflow_runtime.dump(path, {"workloads": [*broad["workloads"], other],
                         "results": [*evidence["results"], {"id": "other", "samples_ns": [20]}]})
    monkeypatch.setattr(workflow_checks, "_reference_baseline_for_attribution", lambda *args: (None, tmp_path, {"sha256": "reference"}))

    def workload(_spec, frozen, tree, **options):
        assert tree == "reference" and options["timing_mode"] == "discovery"
        assert [row["id"] for row in frozen["workloads"]] == ["new"]
        return {"results": [{"id": "new", "samples_ns": [40]}]}

    monkeypatch.setattr(project_analysis, "execute_workloads", workload)
    merged, profile = cumulative.extend_discovery(spec, {}, broad, targets, evidence)
    assert [row["id"] for row in merged["workloads"]] == ["broad", "old", "new"]
    assert {row["id"]: row["samples_ns"] for row in profile["results"]} == {
        "broad": [10], "old": [20], "new": [40]}
    assert evidence["results"] == [{"id": "broad", "samples_ns": [10]}]


def test_paired_measurement_resumes_at_first_incomplete_pair(tmp_path, monkeypatch):
    frozen = manifest(direct("first", "first", 2))
    timing_path = tmp_path / "timing-manifest.json"
    workflow_runtime.dump(timing_path, frozen)
    checkpoint_dir = tmp_path / "pairs"
    checkpoint_dir.mkdir()
    phases = []
    interrupt = True

    def workload(_spec, _manifest, side, **kwargs):
        assert kwargs["workload_path"] == timing_path
        phases.append(side)
        if interrupt and len(phases) == 4:
            raise ControllerStopped()
        return {"results": [{"id": "first", "result": {"value": 2}, "samples_ns": [10],
                             "peak_rss_samples": [20], "native_timed_calls": [{}],
                             "route_observations": [{"protocol": "probe-v1"}],
                             "timing_batch_sizes": [20], "timing_calibration_seconds": [.02],
                             "timing_target_met": True}]}

    monkeypatch.setattr(project_analysis, "PROJECT_PAIRED_PROCESS_SAMPLES", 3)
    monkeypatch.setattr(project_analysis, "execute_workloads", workload)
    with pytest.raises(ControllerStopped):
        project_analysis.execute_paired_workloads(None, frozen, None, samples=3,
            checkpoint_dir=checkpoint_dir, workload_path=timing_path)
    assert phases == ["reference", "candidate", "candidate", "reference"]
    assert [path.name for path in checkpoint_dir.iterdir()] == ["0000.json"]
    phases.clear()
    interrupt = False
    before, after = project_analysis.execute_paired_workloads(None, frozen, None, samples=3,
        checkpoint_dir=checkpoint_dir, workload_path=timing_path)
    assert phases == ["candidate", "reference", "reference", "candidate"]
    assert before == after
    assert before["results"][0]["samples_ns"] == [10, 10, 10]
    assert after["results"][0]["route_observations"] == [{"protocol": "probe-v1"}] * 3
    assert "result" not in json.loads((checkpoint_dir / "0001.json").read_text())["candidate"]["results"][0]
    phases.clear()
    assert project_analysis.execute_paired_workloads(None, frozen, None, samples=3,
        checkpoint_dir=checkpoint_dir, workload_path=timing_path) == (before, after)
    assert not phases


@pytest.mark.parametrize("disposition", ["accepted", "regression", "api_paused", "machine_recovery",
                                          "api_review_paused", "late_repair", "skip",
                                          "retry_skip", "dirty_skip", "writer_stall", "writer_invalid", "broad_regression", "broad_stalled",
                                          "review_inconclusive", "broad_twice", "review_rejected",
                                          "repair_failed_edit", "repair_new_boundary",
                                          "repair_undeclared", "repair_missing_markers", "repair_interrupted",
                                          "repair_unused_entry", "witness_two_reviews", "witness_performance_regression", "cold_warm", "review_handoff", "controller_probe", "controller_probe_failure"])
def test_combined_repair_restart_and_exact_wheel(tmp_path, monkeypatch, disposition):
    source = tmp_path / "source"
    (source / "demo").mkdir(parents=True)
    (source / "demo/__init__.py").touch()
    for name in ("first", "second"):
        (source / f"demo/{name}.py").write_text(f"def {name}(value):\n    return value\n")
    (source / "demo/first.py").write_text("def first(value):\n    return value\n\ndef helper():\n    pass\n")
    (source / "tests").mkdir()
    (source / "tests/test_demo.py").write_text("def test_demo(): assert True\n")
    (source / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "1.0.0"\n')
    controller = tmp_path / "controller"
    spec = prepare_project(str(source), root=controller)
    approve_project_guide(spec.id, "test guide", controller)
    members = [{"id": f"demo/{name}.py::{name}::1", "file": f"demo/{name}.py", "line": 1,
                "function": name, "qualname": name, "tests": ["tests/test_demo.py"],
                "test_node_ids": ["tests/test_demo.py::test_demo"]}
               for name in ("first", "second")]
    plan = {"function_inventory": members, "tasks": [
        {"id": name, "entry_root": row["id"], "member_ids": [row["id"]],
         "workload_ids": [name], "measured_seconds": .1}
        for name, row in zip(("first", "second"), members)]}
    helper = {"id": "demo/first.py::helper::4", "file": "demo/first.py", "line": 4,
              "function": "helper", "qualname": "helper", "tests": ["tests/test_demo.py"]}
    plan["function_inventory"].append(helper)
    plan["tasks"][0]["member_ids"].append(helper["id"])
    broad = manifest(direct("first", "first", 2), direct("second", "second", 3),
                     direct("fallback", "first", 0, "regression", case="fallback", native_required=False))
    targets = cumulative.validate_workloads(manifest(direct("target", "first", 7)))
    store = Store(tmp_path / "state")
    run = workflow_state.create_project_run(spec, store, workflow="cumulative-v1", targets=targets,
                                      target_digest=workflow_analysis.workload_hash(targets))
    task = Path(spec.root) / ".tasks" / f"project-worker-{run}"
    state_path = task / "runs/controller/cumulative-state.json"
    wheel_path = tmp_path / "candidate.whl"
    reference = tmp_path / "reference.whl"
    reference.write_bytes(b"reference")
    reference_site = tmp_path / "reference-site"
    reference_site.mkdir()
    site = tmp_path / "candidate-site"
    site.mkdir()
    config = load_config()
    events = []
    diagnostic_calls = []
    reviewed_wheels = []
    interrupted = False

    def verify(command):
        events.append(command)
        root = task / "candidate/demo"
        assert all("# port" in (root / f"{name}.py").read_text() for name in ("first", "second"))
        result = {"returncode": 0, "timed_out": False, "passed": True}
        if command == "wheel":
            wheel_path.write_text(Git(task).head())
            result.update(final_wheel=str(wheel_path), final_wheel_sha256=cumulative._sha(wheel_path),
                          installation={"site": str(site), "site_sha256": workflow_package.installed_site_hash(site)})
        if command == "mapped_tests" and "# fix combined" not in (root / "first.py").read_text():
            return {"returncode": 1, "timed_out": False, "passed": False, "output": "combined assertion failed"}
        if command == "mapped_tests":
            result["candidate_wheel_sha256"] = cumulative._sha(wheel_path)
        return result

    def ensure_wheel():
        if not wheel_path.exists():
            wheel_path.write_text(Git(task).head())
        return {"returncode": 0, "timed_out": False,
                "final_wheel": str(wheel_path), "final_wheel_sha256": cumulative._sha(wheel_path),
                "installation": {"site": str(site), "site_sha256": workflow_package.installed_site_hash(site)}}

    project_checks = SimpleNamespace(run=verify, ensure_wheel=ensure_wheel, installed_site=site)

    def workloads(spec, frozen, tree, *, samples=1, timing_mode="smoke", **kwargs):
        assert (Path(spec.root) / "runs/bundle/frozen-workloads.json").is_file()
        invocation_count = 1 if timing_mode == "smoke" else 9
        rows = []
        for item in frozen["workloads"]:
            identifier = item["id"]
            count = int(tree == "candidate" and identifier != "fallback" and disposition != "skip")
            if disposition == "cold_warm" and count and identifier == "first":
                count = 4
            ns = 100
            if tree == "candidate":
                performance_fixed = "# fix performance" in (task / "candidate/demo/second.py").read_text()
                ns = {"first": 50, "second": 125 if disposition == "regression" and not performance_fixed else 50,
                      "target": 25, "fallback": 100}[identifier]
            symbol = f"{spec.adapter['extension_import_name']}.{item['function']}"
            symbols = {symbol: count} if count else {}
            new_helper = (task / "candidate/demo/first.py").is_file() and "# new helper" in (
                task / "candidate/demo/first.py").read_text()
            if tree == "candidate" and new_helper and identifier in {"first", "target"}:
                symbols[f"{spec.adapter['extension_import_name']}.new_helper"] = 1
                count += 1
            route_observation = {"protocol": "dispatch-observation-v1",
                "candidate_extension_entries": count,
                "candidate_extension_symbols": symbols,
                "upstream_extension_symbols": {}, "possible_upstream_replay": False,
                "marker_events": ([{"event": "native_entry", "operation": item["function"]},
                                   {"event": "native_used", "operation": item["function"]}]
                                  if count else []),
                "result_selection": "native_used" if count else "unknown-without-shim-marker"}
            if tree == "candidate" and new_helper and disposition == "repair_missing_markers":
                route_observation.update(marker_events=[], result_selection="unknown-without-shim-marker")
            rows.append({"id": identifier, "result": {"value": item["args"][0]},
                         "samples_ns": [ns] * samples, "peak_rss_bytes": 1000,
                             "route_observation": route_observation,
                         "route_observations": [route_observation] * samples,
                         "native_timed_calls": [{"expected": count * invocation_count,
                             "delta": count * invocation_count, "observed_calls_per_invocation": count,
                             "timed_invocations": invocation_count, "extension_loaded": tree == "candidate",
                             "timing_batch_aligned": True, "symbols": symbols}] * samples})
            if disposition == "cold_warm":
                rows[-1]["result"]["status"] = "return"
            if disposition == "cold_warm" and timing_mode == "smoke":
                row = rows[-1]
                row["result"]["status"] = "return"
                initial = copy.deepcopy(row["native_timed_calls"][0])
                if tree == "candidate" and identifier == "first":
                    initial.update(delta=1131, observed_calls_per_invocation=1131, symbols={symbol: 1131})
                row.update(native_accounting_protocol="cold-warm-v1", smoke_observations=[[
                    {"phase": phase, "result": row["result"],
                     "native_timed_calls": initial if phase == "initial" else row["native_timed_calls"][0],
                     "route_observation": route_observation}
                    for phase in ("initial", "warm-1", "warm-2")] for _ in range(samples)])
        if timing_mode == "smoke":
            events.append(f"{tree} smoke")
        return {"results": rows, "workloads": frozen}

    def paired(spec, frozen, candidate_site, *, samples, mode, **kwargs):
        if mode == "diagnostic":
            diagnostic_calls.append(workflow_analysis.workload_hash(frozen))
            return tuple(workloads(spec, frozen, tree, samples=samples, timing_mode=mode)
                         for tree in ("reference", "candidate"))
        events.append("timing")
        assert samples == 405 and mode == "final" and candidate_site == site
        assert project_analysis._manifest_is_frozen_subset(frozen, kwargs["workload_path"])
        state = json.loads(state_path.read_text())
        assert state["approved"]["review"]["verdict"] == "approve"
        assert reviewed_wheels[-1] == state["verification"]["wheel"]["final_wheel_sha256"] == cumulative._sha(wheel_path)
        return tuple(workloads(spec, frozen, tree, samples=samples, timing_mode=mode)
                     for tree in ("reference", "candidate"))

    real_agent = workflow_agent.run_agent

    def witness_runner(candidate_hash):
        def execute(source):
            content = (task / "candidate/demo/first.py").read_text()
            required = 2 if "package.second" in source else 1
            fixed = content.count("# fix review") >= required and "# break witness" not in content
            value = required
            row = {"schema_version": 2, "source": source, "package": "demo",
                "witness_hash": hashlib.sha256(source.encode()).hexdigest(),
                "reference_wheel_sha256": hashlib.sha256(reference.read_bytes()).hexdigest(),
                "candidate_wheel_sha256": candidate_hash, "stable": True, "inconclusive": False,
                "reproducible_difference": not fixed,
                "outcomes": {"reference": [{"status": "return", "value": value}] * 2,
                             "candidate": [{"status": "return", "value": value if fixed else 0}] * 2}}
            row["receipt_id"] = hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()[:24]
            path = task / "runs/bundle/review-witness-receipts.json"
            receipts = json.loads(path.read_text()) if path.exists() else {"receipts": []}
            receipts["receipts"] = [old for old in receipts["receipts"] if old["receipt_id"] != row["receipt_id"]] + [row]
            workflow_runtime.dump(path, receipts)
            return row
        return execute

    async def agent(_client, registry, _store, _run, session, _system, context, *_args, **_options):
        nonlocal interrupted
        events.append(session.split("-")[1])
        prompt = json.loads(context)
        git = Git(task)
        if "packet" in prompt:
            name = prompt["packet"]["id"]
            path = f"candidate/demo/{name}.py"
            assert registry.allowed_commands == {"check", "diagnose"}
            assert all((task / path).exists() for path in prompt["readable_paths"])
            assert "readable" not in prompt["packet"]
            assert f"def {name}(value):" in prompt["source_excerpts"][0]["content"]
            if disposition == "writer_stall":
                assert session.endswith("-0")
                calls = [fake_response((f"read-{i}", "read_file", {"path": path,
                           "start_line": 1, "max_lines": 1})) for i in range(13)]
                for i in (1, 6):
                    calls[i] = fake_response((f"probe-{i}", "run_cmd", {"command_id": "diagnose"}))
                client = FakeClient(calls)
                result = await real_agent(client, registry, _store, _run, session, _system, context, *_args, **_options)
                assert len(client.requests) == 13
                assert "already measured" in json.dumps(client.requests[2]["messages"])
                assert "4 turns left" in json.dumps(client.requests[9]["messages"])
                return result
            if disposition == "writer_invalid":
                return SimpleNamespace(status="submitted", result={"status": "failed",
                    "notes": "No valid implementation submitted."}, reason="")
            if name == "second" and disposition not in {"skip", "retry_skip", "dirty_skip"}:
                assert "# port" in (task / "candidate/demo/first.py").read_text()
            if disposition == "skip":
                return SimpleNamespace(status="submitted", result={"status": "skip",
                    "skip_reason": "The measured work is cheaper to retain upstream.",
                    "files_changed": [], "implemented_member_ids": [], "native_entry_points": [],
                    "blockers": [], "notes": ""}, reason="")
            if disposition == "dirty_skip":
                attempt = int(session.rsplit("-", 1)[-1])
                if attempt == 0:
                    (task / path).write_text((task / path).read_text() + "# invalid skipped edit\n")
                    git.checkpoint(path, "Checkpoint invalid skip")
                return SimpleNamespace(status="submitted", result={"status": "skip",
                    "skip_reason": "No work can be removed.", "files_changed": [],
                    "implemented_member_ids": [], "native_entry_points": [],
                    "blockers": [], "notes": ""}, reason="")
            if disposition == "retry_skip":
                attempt = int(session.rsplit("-", 1)[-1])
                if attempt == 0:
                    (task / path).write_text((task / path).read_text() + "# failed attempt\n")
                    git.checkpoint(path, "Checkpoint failed packet")
                    return SimpleNamespace(status="submitted", result={"status": "failed",
                        "files_changed": [], "implemented_member_ids": [], "native_entry_points": [],
                        "blockers": [], "notes": "No valid native implementation submitted."}, reason="")
                assert "# failed attempt" not in (task / path).read_text()
                return SimpleNamespace(status="submitted", result={"status": "skip",
                    "skip_reason": "The measured work is cheaper to retain upstream.",
                    "files_changed": [], "implemented_member_ids": [], "native_entry_points": [],
                    "blockers": [], "notes": ""}, reason="")
            if name == "second" and interrupted:
                assert "# port" in (task / path).read_text()
                saved = json.loads(state_path.read_text())
                assert saved["next_packet"] == 1 and saved["inflight"]["base"] == prompt["checkpoint"]
                assert git._run("merge-base", saved["inflight"]["base"], "HEAD") == saved["inflight"]["base"]
            else:
                (task / path).write_text((task / path).read_text() + "# port\n")
                if name == "second" and disposition == "regression" and session.endswith("-1"):
                    (task / path).write_text((task / path).read_text() + "# fix performance\n")
                git.checkpoint(path, f"Port {name}")
                if disposition == "accepted" and name == "first":
                    before = len(diagnostic_calls)
                    first = await registry.execute("run_cmd", {"command_id": "diagnose"})
                    repeat = await registry.execute("run_cmd", {"command_id": "diagnose"})
                    assert repeat == {**first, "reused": True}
                    assert len(diagnostic_calls) == before + 1
                if name == "second" and disposition in {"accepted", "controller_probe", "controller_probe_failure"}:
                    interrupted = True
                    raise ControllerStopped()
            deferred = [{"id": helper["id"], "reason": "retain the original helper"}] if name == "first" else []
            return SimpleNamespace(status="submitted", result={"status": "done",
                                   "native_entry_points": [name, "native_call_count"],
                                   "implemented_member_ids": prompt["packet"]["members"],
                                   "deferred_members": deferred}, reason="")
        if "diagnostic" in prompt:
            assert registry.allowed_commands == {"check", "clippy", "wheel", "mapped_tests", "smoke", "diagnose", "replay_review_witnesses"}
            assert not registry.require_progress
            assert "dispatch-observation-v1" in _system[0]["text"]
            assert registry.checks.validate_result is not None
            receipt = json.loads((task / prompt["diagnostic"]["path"]).read_text())
            if receipt["stage"] == "performance":
                assert prompt["failure"]["performance"]["comparison"]
                if receipt["failed_check"] == "broad_mix":
                    if disposition == "broad_stalled":
                        return SimpleNamespace(status="failed", result=None, reason="no useful edit")
                    path = "candidate/demo/first.py"
                    (task / path).write_text((task / path).read_text() + "# fix combined\n")
                    git.checkpoint(path, "Preserve combined correctness while repairing the broad screen")
                path = "candidate/demo/second.py"
                (task / path).write_text((task / path).read_text() + "# fix performance\n")
                if disposition == "witness_performance_regression":
                    first = task / "candidate/demo/first.py"
                    first.write_text(first.read_text() + "# break witness\n")
                    git.checkpoint("candidate/demo/first.py", "Accidentally regress a previously fixed witness")
                git.checkpoint(path, "Tune measured slow workload")
                with pytest.raises(ValueError, match="run diagnose|witness regressions"):
                    registry.checks.validate_result({"native_entry_points": prompt["retained_native_entry_points"]})
                probe = await registry.execute("run_cmd", {"command_id": "diagnose"})
                repeat = await registry.execute("run_cmd", {"command_id": "diagnose"})
                assert repeat == {**probe, "reused": True}
                assert probe["measurement_role"] == "three-pair performance repair diagnostic"
                if disposition == "broad_twice":
                    assert not probe["passed"]
                    with pytest.raises(ValueError, match="three-pair per-case"):
                        registry.checks.validate_result({"native_entry_points": prompt["retained_native_entry_points"]})
                    (task / path).write_text((task / path).read_text() + "# fix performance\n")
                    git.checkpoint(path, "Resolve the measured per-case regression within the repair")
                    assert (await registry.execute("run_cmd", {"command_id": "diagnose"}))["passed"]
                return SimpleNamespace(status="submitted", result={"status": "done",
                    "native_entry_points": prompt["retained_native_entry_points"]}, reason="")
            path = "candidate/demo/first.py"
            change = "# fix review" if receipt["stage"] == "review" else "# fix combined"
            if receipt["stage"] == "correctness":
                assert receipt["receipt"]["output"] == "combined assertion failed"
                assert prompt["failure"]["detail"] == "combined assertion failed"
            assert git.head() == prompt["checkpoint"]
            attempt = int(session.rsplit("-", 1)[-1])
            if disposition == "repair_interrupted":
                (task / path).write_text((task / path).read_text() + "# uncertain edit\n")
                return SimpleNamespace(status="interrupted", result=None, reason="uncertain pending mutation")
            if disposition == "repair_failed_edit":
                assert "# unsubmitted" not in (task / path).read_text()
                if attempt == 1 and not interrupted:
                    interrupted = True
                    raise ControllerStopped()
                (task / path).write_text((task / path).read_text() + "# unsubmitted\n")
                return SimpleNamespace(status="failed", result=None, reason="session reached its 120-turn limit")
            if disposition == "api_paused":
                    return SimpleNamespace(status="api_error", result=None,
                                           reason="fixture provider unavailable (HTTP 402)")
            if disposition == "late_repair" and attempt < 5:
                if attempt == 1:
                    assert prompt["previous_repair"]["reason"] == "fixture writer made no changes"
                if attempt in {0, 2}:
                    return SimpleNamespace(status="failed", result=None, reason="fixture writer made no changes")
                change = "# fix combined" if attempt == 3 else f"# attempted fix {attempt}"
            (task / path).write_text((task / path).read_text() + change + "\n")
            if (disposition.startswith("repair_") and disposition != "repair_unused_entry"
                    and receipt["stage"] != "review"):
                (task / path).write_text((task / path).read_text() + "# new helper\n")
            git.checkpoint(path, change)
            entries = prompt["retained_native_entry_points"]
            if disposition in {"repair_new_boundary", "repair_missing_markers", "repair_unused_entry"}:
                entries = [*entries, f"{spec.adapter['extension_import_name']}.new_helper"]
            if disposition.startswith("repair_"):
                probe = await registry.execute("run_cmd", {"command_id": "diagnose"})
                assert probe["passed"] is (disposition != "repair_missing_markers")
                assert ("new_helper" in json.dumps(probe["observed_native_entry_points"])) is (
                    disposition != "repair_unused_entry")
                submission = {"status": "done", "files_changed": [], "deviations": [],
                    "blockers": [], "notes": "repair", "implemented_member_ids": [],
                    "native_entry_points": entries}
                if disposition in {"repair_missing_markers", "repair_undeclared"}:
                    with pytest.raises(ValueError, match="repair native boundary is unverified"):
                        await registry.execute("submit_result", submission)
                elif disposition == "repair_unused_entry":
                    with pytest.raises(ValueError, match="no frozen workload executed"):
                        await registry.execute("submit_result", submission)
                else:
                    assert await registry.execute("submit_result", submission) == submission
            return SimpleNamespace(status="submitted", result={"status": "done",
                "native_entry_points": entries}, reason="")
        reviewed_wheels.append(prompt["verification_evidence"]["final_native_wheel"]["sha256"])
        if disposition == 'review_handoff':
            if len(reviewed_wheels) == 1:
                verdict = {'verdict': 'inconclusive', 'reason': 'Need focused override witnesses', 'issues': []}
                _store.event(_run, 'message', {'session': session, 'completed_turn': {'turn': 175}})
                _store.event(_run, 'agent_end', {'session': session,
                    'outcome': {'status': 'submitted', 'result': verdict}})
                return SimpleNamespace(status='submitted', result=verdict, reason='')
            assert prompt['previous_static_review']['turns_spent'] == 175
            assert prompt['previous_static_review']['notes']['reason'] == 'Need focused override witnesses'
            assert prompt['previous_static_review']['approval'] is False
            assert _options['max_turns'] == 180
            return SimpleNamespace(status='submitted', result={'verdict': 'approve', 'issues': []}, reason='')
        expected_turns = 7 if disposition == 'machine_recovery' and interrupted else config["limits"]["cumulative_reviewer_turns"]
        assert _options["max_turns"] == expected_turns
        if disposition == 'machine_recovery' and not interrupted:
            interrupted = True
            _store.event(_run, 'message', {'session': session, 'completed_turn': {'turn': 173}})
            return SimpleNamespace(status='api_pause', result=None, reason='client timeout before a response body')
        if disposition == "api_review_paused":
            return SimpleNamespace(status="api_error", result=None,
                                   reason="fixture reviewer provider unavailable")
        if disposition == "review_inconclusive":
            return SimpleNamespace(status="submitted", result={"verdict": "inconclusive",
                "reason": "Required protocol behavior remains unverified", "issues": []}, reason="")
        verdict = "changes_required" if len(reviewed_wheels) == 1 or disposition == "review_rejected" else "approve"
        issues = []
        if disposition.startswith("witness_"):
            failing_rounds = 2 if disposition == "witness_two_reviews" else 1
            if len(reviewed_wheels) <= failing_rounds:
                operation = "first" if len(reviewed_wheels) == 1 else "second"
                source = f"def probe(package): return package.{operation}(1)\n"
                receipt = witness_runner(reviewed_wheels[-1])(source)
                assert receipt["reproducible_difference"]
                issues = [{"category": "behavioral", "severity": "medium",
                    "description": "Synthetic stateful compatibility regression", "evidence_receipt_ids": [receipt["receipt_id"]]}]
                verdict = "changes_required"
        return SimpleNamespace(status="submitted", result={"verdict": verdict, "issues": issues}, reason="")

    monkeypatch.setattr(workflow_checks, "_project_checks", lambda *args: (project_checks, None, None))
    monkeypatch.setattr(project_analysis, "execute_workloads", workloads)
    monkeypatch.setattr(project_analysis, "execute_paired_workloads", paired)
    monkeypatch.setattr(workflow_agent, "run_agent", agent)
    monkeypatch.setattr(workflow_review, "_implementation_review_registry", lambda *args, **kwargs: None)
    monkeypatch.setattr(workflow_review, "_make_review_witness_runner", lambda *args: None)
    controller_probes = []
    if disposition in {'controller_probe', 'controller_probe_failure'}:
        def controller_runner(source):
            controller_probes.append(source)
            return {'stable': True, 'inconclusive': False, 'reproducible_difference': disposition == 'controller_probe_failure',
                    'receipt_id': 'controller-proof', 'witness_hash': hashlib.sha256(source.encode()).hexdigest()}
        monkeypatch.setattr(workflow_review, '_make_review_witness_runner', lambda *args: controller_runner)
    if disposition.startswith("witness_"):
        monkeypatch.setattr(workflow_review, "_make_review_witness_runner", lambda *args: witness_runner(args[-2]))
    if disposition == "witness_performance_regression":
        def review_then_slow_screen(*args, **kwargs):
            reviewed = "# fix review" in (task / "candidate/demo/first.py").read_text()
            tuned = "# fix performance" in (task / "candidate/demo/second.py").read_text()
            return {"passed": not reviewed or tuned, "comparison": {"regressions": ["second"] if reviewed and not tuned else []}}
        monkeypatch.setattr(cumulative, "_broad_mix_screen", review_then_slow_screen)
    if disposition in {"broad_regression", "broad_stalled", "broad_twice"}:
        screens = []

        def broad_screen(*args, **kwargs):
            required_fixes = 2 if disposition == "broad_twice" else 1
            passed = (task / "candidate/demo/second.py").read_text().count("# fix performance") >= required_fixes
            screens.append(passed)
            return {"passed": passed, "reason": "supported per-case regression",
                    "comparison": {"regressions": [] if passed else ["second"]}}

        monkeypatch.setattr(cumulative, "_broad_mix_screen", broad_screen)

    async def execute():
        return await cumulative.execute(spec, run, None, store, config, plan, broad, store.run(run)["metadata"],
                                       {"path": str(reference), "sha256": hashlib.sha256(reference.read_bytes()).hexdigest()},
                                       reference_site)

    if disposition in {"accepted", "repair_failed_edit", "controller_probe", "controller_probe_failure"}:
        with pytest.raises(ControllerStopped):
            asyncio.run(execute())
    if disposition in {'controller_probe', 'controller_probe_failure'}:
        saved = json.loads(state_path.read_text())
        saved['controller_regression_witnesses'] = ['def probe(package): return package.first(1)\n']
        state_path.write_text(json.dumps(saved))
    if disposition == 'machine_recovery':
        assert asyncio.run(execute())['state'] == 'paused'
        paused = json.loads(state_path.read_text())
        host = paused['binding']['measurement_host']
        store.event(run, 'machine_recovery', {'previous_host': host, 'new_host': host,
                                             'payload_sha256': 'a' * 64})
    if disposition == 'review_handoff':
        assert asyncio.run(execute())['state'] == 'implementation_review_incomplete'
        previous = json.loads(state_path.read_text())
        assert 'active_review' not in previous
        assert previous['last_review']['verdict'] == 'inconclusive'
        old = previous['binding']
        migration = {key: old[key] for key in ('runtime_identity', 'benchmark_runner_hash')}
        migration.update({'previous_' + key: old[key] for key in ('runtime_identity', 'benchmark_runner_hash')})
        store.event(run, 'machine_recovery', {'previous_host': old['measurement_host'], 'new_host': old['measurement_host'],
            'payload_sha256': 'b' * 64, 'migration': migration})
    result = asyncio.run(execute())
    assert callable(project_checks.smoke)
    if disposition == "accepted":
        checks = [event["payload"] for event in store.events(run, "verification_result")]
        assert any(row["command"] == "mapped_tests" and not row["passed"] for row in checks[:-5])
        assert [row["command"] for row in checks[-5:]] == ["check", "clippy", "wheel", "mapped_tests", "smoke"]
        assert all(row["passed"] for row in checks[-5:])
    store.close()
    expected = {"accepted": "accepted", "regression": "accepted", "machine_recovery": "accepted",
                    "api_paused": "blocked", "api_review_paused": "blocked",
                "late_repair": "cumulative_repair_limit", "skip": "search_exhausted",
                "retry_skip": "search_exhausted", "dirty_skip": "search_exhausted", "writer_stall": "writer_failed",
                "writer_invalid": "writer_failed",
                "broad_regression": "accepted", "broad_stalled": "writer_failed",
                "review_inconclusive": "implementation_review_incomplete",
                "broad_twice": "accepted", "review_rejected": "implementation_review_rejected",
                "repair_failed_edit": "writer_failed", "repair_new_boundary": "accepted",
                "repair_undeclared": "writer_failed", "repair_missing_markers": "writer_failed",
                "repair_interrupted": "paused", "repair_unused_entry": "writer_failed",
                "witness_two_reviews": "accepted", "witness_performance_regression": "writer_failed", "cold_warm": "accepted", "review_handoff": "accepted", "controller_probe": "accepted", "controller_probe_failure": "writer_failed"}
    assert result["state"] == expected[disposition]
    if disposition == 'controller_probe_failure':
        assert controller_probes and not reviewed_wheels
        assert 'review' not in events and 'timing' not in events
        return
    if disposition == 'controller_probe':
        assert controller_probes
        assert result['verification']['review_witnesses']['controller_regressions_replayed'] == 1
        assert result['verification']['review_witnesses']['passed']
    if disposition == "cold_warm":
        state = json.loads(state_path.read_text())
        assert state["counts"]["first"] == 4
        assert state["verification"]["smoke"]["initial_native_timed_calls"]["first"][0]["delta"] == 1131
        assert result["performance"]["process_pairs"] == 405
        assert result["performance"]["native_calls_verified"]
    if disposition == "witness_performance_regression":
        state = json.loads(state_path.read_text())
        assert state["last_repair"]["promoted"] is False
        assert "review witness regressions remain" in state["last_repair"]["reason"]
        assert "# break witness" not in (task / "candidate/demo/first.py").read_text()
        assert len(reviewed_wheels) == 1 and "timing" not in events
        return
    if disposition == "witness_two_reviews":
        state = json.loads(state_path.read_text())
        assert state["review_repair_count"] == 2 and len(reviewed_wheels) == 3
        assert len(state["review_regression_receipts"]) == 2
        assert state["verification"]["review_witnesses"]["passed"]
        assert state["verification"]["review_witnesses"]["replayed"] == 2
    if disposition == "repair_interrupted":
        state = json.loads(state_path.read_text())
        assert state["inflight"]["session"] == "cumulative-repair-0"
        assert state["repair_count"] == 0
        assert "# uncertain edit" in (task / "candidate/demo/first.py").read_text()
        assert not Git(task).clean()
        assert "review" not in events and "timing" not in events
        return
    if disposition in {"repair_failed_edit", "repair_undeclared", "repair_missing_markers", "repair_unused_entry"}:
        state = json.loads(state_path.read_text())
        assert state["repair_count"] == 2 and state["last_repair"]["promoted"] is False
        assert result["termination_class"] == "implementation-failure"
        assert "# unsubmitted" not in (task / "candidate/demo/first.py").read_text()
        assert "# new helper" not in (task / "candidate/demo/first.py").read_text()
        assert state["native_entries"] == ["first", "native_call_count", "second"]
        assert "review" not in events and "timing" not in events
        assert "Restore candidate after rejected cumulative repair" in Git(task)._run("log", "--format=%s")
        assert state["last_repair"]["checkpoint"] != state["last_repair"]["restored_checkpoint"]
        return
    if disposition == "repair_new_boundary":
        state = json.loads(state_path.read_text())
        assert f"{spec.adapter['extension_import_name']}.new_helper" in state["native_entries"]
        assert state["last_repair"]["promoted"] is True
    if disposition == "review_rejected":
        state = json.loads(state_path.read_text())
        assert state["review_repair_count"] == 2 and state["repair_count"] == 3
        assert len(reviewed_wheels) == 3
        assert "approved" not in state and "timing" not in events
        return
    if disposition == "review_inconclusive":
        state = json.loads(state_path.read_text())
        assert result["reason"] == "Required protocol behavior remains unverified"
        assert result["candidate_wheel_sha256"] == state["verification"]["wheel"]["final_wheel_sha256"]
        assert "approved" not in state
        assert events[-1] == "review" and "timing" not in events
        return
    if disposition == "broad_stalled":
        assert "review" not in events and "timing" not in events
        assert events.count("repair") == 2
        assert not any(screens)
        return
    if disposition in {"broad_regression", "broad_twice"}:
        assert screens[0] is False and screens[-1] is True
    if disposition == "broad_twice":
        state = json.loads(state_path.read_text())
        assert state["repair_count"] == 2 and state["review_repair_count"] == 1
    if disposition == "late_repair":
        assert json.loads(state_path.read_text())["repair_count"] == 2
        assert result["non_review_repair_count"] == 2
        assert "timing" not in events
        return
    if disposition in {"skip", "retry_skip", "dirty_skip", "writer_stall", "writer_invalid"}:
        state = json.loads(state_path.read_text())
        assert len(state["skipped_packets"]) == 2
        if disposition == "writer_stall":
            assert all(packet["receipt"]["turns"] == 13 for packet in state["skipped_packets"])
        if disposition in {"writer_stall", "writer_invalid"}:
            assert result["termination_class"] == "implementation-failure"
            assert len(result["failed_packets"]) == 2
            assert all(packet["failure_stage"] == "writer" for packet in result["failed_packets"])
            assert "installed-wheel diagnostic" not in result["reason"]
            assert not list((task / "runs/bundle").glob("packet-diagnostic-*.json"))
        assert "review" not in events and "timing" not in events
        assert "# port" not in (task / "candidate/demo/first.py").read_text()
        assert "# port" not in (task / "candidate/demo/second.py").read_text()
        if disposition == "retry_skip":
            assert "# failed attempt" not in (task / "candidate/demo/first.py").read_text()
            assert "cumulative" in Git(task)._run("log", "--format=%s", "-1")
            assert state["packet_start"] == Git(task).head()
        if disposition == "dirty_skip":
            assert "# invalid skipped edit" not in (task / "candidate/demo/first.py").read_text()
            assert "cumulative" in Git(task)._run("log", "--format=%s", "-1")
        return
    if disposition == "api_paused":
        state = json.loads(state_path.read_text())
        assert result["blocker"]["reason"] == "fixture provider unavailable (HTTP 402)"
        assert result["blocker"]["code"] == "http-402"
        assert result["blocker"]["http_status"] == 402
        assert result["blocker"]["checkpoint"] == Git(task).head()
        assert state["provider_blocker"] == result["blocker"]
        assert "review" not in events and "timing" not in events
        assert events.count("repair") == 1
        return
    if disposition == "api_review_paused":
        state = json.loads(state_path.read_text())
        assert result["blocker"]["reason"] == "fixture reviewer provider unavailable"
        assert result["blocker"]["code"] == "model-provider-unavailable"
        assert result["blocker"]["checkpoint"] == Git(task).head()
        assert result["candidate_wheel_sha256"] == state["verification"]["wheel"]["final_wheel_sha256"]
        assert "approved" not in state
        assert events[-1] == "review" and "timing" not in events
        return
    if disposition == "late_repair":
        assert events.count("repair") == 5
        assert events.count("mapped_tests") == 6
    assert events.count("timing") == 1
    assert events[-3:] == ["candidate smoke", "review", "timing"]
    assert json.loads(state_path.read_text())["implemented_members"] == [members[0]["id"], members[1]["id"]]
    assert len(set(reviewed_wheels)) == (1 if disposition in {'machine_recovery', 'review_handoff'} else
                                       3 if disposition == 'witness_two_reviews' else 2)
    if disposition == 'machine_recovery':
        recovered = json.loads(state_path.read_text())
        assert recovered['binding']['recovery_generation'] == 'a' * 64
        assert recovered['repair_count'] == 1 and recovered['review_repair_count'] == 0
    summary = result["speedup_summary"]
    assert summary["targeted_workloads"][0]["speedup"] == 4
    assert summary["overall"]["workload_ids"] == ["first", "second"]
    assert (task / "runs/bundle/final-samples.json").is_file()
    assert cumulative._sha(task / "runs/bundle/confirmed-wheel/candidate.whl") == reviewed_wheels[-1]
    assert all("# port" in (Path(spec.root) / f"candidate/demo/{name}.py").read_text()
               for name in ("first", "second"))
    if disposition == "regression":
        assert not json.loads(state_path.read_text()).get("performance_repair_count")


def test_final_boundary_keeps_unexplained_missing_packet_as_failure():
    extension = 'demo._portlab_native'
    symbols = {extension + '.bulk': 1}
    row = {'id': 'decode', 'result': {'status': 'return', 'value': 7},
           'native_timed_calls': {'delta': 1, 'expected': 1,
               'observed_calls_per_invocation': 1, 'timed_invocations': 1,
               'extension_loaded': True, 'symbols': symbols},
           'route_observations': [{'protocol': 'dispatch-observation-v1',
               'candidate_extension_entries': 1, 'candidate_extension_symbols': symbols,
               'result_selection': 'native_used', 'marker_events': [
                   {'event': 'native_entry', 'operation': 'bulk'},
                   {'event': 'native_used', 'operation': 'bulk'}]}]}
    evidence = {'results': [row]}
    plan = cumulative.validate_workloads(manifest(direct('decode', 'decode', 1)))
    prior = {'id': 'helper', 'native_entry_points': [extension + '.helper']}
    current = {'id': 'bulk', 'native_entry_points': [extension + '.bulk']}
    gate, _, _ = cumulative._observed_boundary(evidence, evidence, plan,
        [extension + '.bulk'], [prior, current], extension, targets={'decode'})
    assert not gate['passed']
    assert gate['native_call_diagnostics'][0]['code'] == 'packet-native-entry-not-observed'
    prior.update(outcome='superseded', superseded_by='bulk')
    gate, _, _ = cumulative._observed_boundary(evidence, evidence, plan,
        [extension + '.bulk'], [prior, current], extension, targets={'decode'})
    assert gate['passed']
