import json
import ast
import base64
import csv
import hashlib
import io
import platform
import asyncio
import copy
import shutil
from pathlib import Path
import sys
import sysconfig
from types import ModuleType, SimpleNamespace

import pytest

from harness import discovery as workflow_discovery
from harness import project_analysis as workflow_analysis
from harness import project_checks as workflow_checks
from harness import project_package as workflow_package
from harness import project_profiling as workflow_profiling
from harness import project_review as workflow_review
from harness import project_run_state as workflow_state
from harness import project_writer as workflow_writer
from harness import runtime as workflow_runtime
from harness.project_analysis import (ProjectProfiler, paired_compare, paired_ratios, rank_hotspots, validate_workloads, workload_hash,
    _public_workload_hash, _manifest_is_frozen_subset, research_profile, PROJECT_PAIRED_PROCESS_SAMPLES,
    PROJECT_SEARCH_PROCESS_SAMPLES, PROJECT_SEARCH_TIMING_BATCHES, execute_paired_workloads)
from harness.config import load_config
from harness.projects import (approve_project_guide, configure_project, load_project,
                              prepare_project, live_preflight_project, ProjectSpec,
                              _configuration_hash, _publish_configuration)
from harness.git import Git
from harness.tools import Registry
from harness.discovery import SCHEMA as DISCOVERY_SCHEMA
from harness.project_writer import (
    _eligibility_inconsistency,
    _prepare_writer_task,
    _next_ranked_region,
    _writer_report_is_blocked,
    _stable_region_id,
    _restore_review_checkpoint_if_needed,
    _worker_changes_within_declared_outputs,
    _select_writer_session,
    _project_command_timeout,
    _performance_recovery_summary,
    _resumed_frozen_task_manifest,
)
from harness.project_review import _implementation_review_session, _pristine_review_source
from harness.project_run_state import (
    _optimizer_state,
    _complete_optimizer_region,
    _complete_ranked_region_and_advance,
    _complete_blocked_writer_region,
    _reactivate_review_repair,
    _review_repair_resume_state,
    _review_fix_failure_evidence,
    _record_optimizer_round,
    _search_round_action,
    _region_failure_action,
    _final_confirmation_action,
    finished_acceleration_result,
)
from harness.project_profiling import _research_plan_binding_matches, _writer_prompt_context
from harness.project_checks import (
    _candidate_output_fingerprint,
    _candidate_manifest_for_regions,
    _load_candidate_native_manifest,
    _native_call_diagnostics,
    _native_timing_evidence_verified,
    _native_call_summary,
    _candidate_native_smoke_gate,
    _retained_wheel_rebuild_equivalence,
    _verification_receipt_failed,
    _import_verification_error,
)
from harness.project_benchmark import (MAX_TIMING_BATCH_CALLS, MAX_TIMING_BATCH_INPUT_BYTES,
                                       MIN_TIMING_CALIBRATION_SECONDS,
                                       native_extension_names, outcome, pin_benchmark_process,
                                       profile_call, run_discovery_sample, run_manifest, snapshot)
from harness.project_package import (canonicalize_wheel_archive, install_wheel,
                                     merge_native_wheel, wheel_content_sha256)
from harness.project_build import BuildBlocker, locked_wheels
from harness.project_adapter import infer_adapter, project_contract, validate_adapter
from harness.project_checks import ProjectChecks
from harness import project_workflow
from harness import project_benchmark
from harness.project_run_state import create_project_run
from harness.project_workflow import execute_project_run
from harness.project_profiling import profile_project
from harness.sandbox import Jail, sandbox_for
from harness.project_checks import baseline_project
from harness.runtime import ROOT


def test_diagnostic_manifest_must_be_an_exact_subset_of_the_frozen_workloads(tmp_path):
    frozen = validate_workloads({"schema_version": 1, "workloads": [
        {"id": "encode", "module": "demo.codec", "function": "encode", "role": "primary",
         "args": ["x"], "kwargs": {}},
        {"id": "decode", "module": "demo.codec", "function": "decode", "role": "primary",
         "args": ["x"], "kwargs": {}}]})
    path = tmp_path / "frozen-workloads.json"
    path.write_text(json.dumps(frozen))
    selected = {"schema_version": 1, "workloads": [frozen["workloads"][0]]}

    assert _manifest_is_frozen_subset(selected, path)
    selected["workloads"][0] = {**selected["workloads"][0], "args": ["different"]}
    assert not _manifest_is_frozen_subset(selected, path)
from harness.llm import FakeClient, fake_response


def test_reference_attribution_keeps_each_mix_cached(tmp_path, monkeypatch):
    spec = SimpleNamespace(root=tmp_path, source_hash="source", configuration_hash="config",
                           environment_lock={"sha256": "environment"})
    evidence = workflow_checks._evidence_root(spec)
    baseline = evidence / "workload-baseline.json"
    workflow_runtime.dump(baseline, {"workload_hash": "frozen", "results": []})
    baseline_bytes = baseline.read_bytes()
    monkeypatch.setattr(workflow_checks, "_reference_baseline_for_attribution",
                        lambda spec, config: ({"result": {"passed": True}}, tmp_path, {"sha256": "wheel"}))
    measured = []

    def measure(spec, manifest, tree, **kwargs):
        digest = workload_hash(manifest)
        measured.append(digest)
        return {"workload_hash": digest, "results": [{"profile": {}}]}

    monkeypatch.setattr(workflow_checks, "execute_workloads", measure)
    monkeypatch.setattr(workflow_profiling, "execute_workloads", measure)
    monkeypatch.setattr(project_workflow, "execute_workloads", measure)
    mixes = [validate_workloads({"schema_version": 1, "workloads": [
        {"id": name, "module": "demo", "function": "value", "role": "primary", "args": [value]}
    ]}) for value, name in enumerate(("configured", "selected"))]

    for manifest in [*mixes, *mixes]:
        report = workflow_profiling._profile_reference_workloads(spec, {}, manifest)
        assert report["workload_hash"] == workload_hash(manifest)

    assert measured == [workload_hash(manifest) for manifest in mixes]
    assert baseline.read_bytes() == baseline_bytes


def test_writer_scope_uses_profile_relative_source_paths(tmp_path):
    root = tmp_path / "project"
    source = root / "reference/src/demo/parser.py"
    source.parent.mkdir(parents=True)
    source.write_text("def parse_value(text):\n    return text\n")
    spec = SimpleNamespace(root=root, reference="reference", candidate="candidate",
                           import_root="src", adapter={"package": "demo", "modules": ["demo"]},
                           tests=[])
    inventory = [{"id": "src/demo/parser.py::parse_value::1"}]
    opportunity = {"file": "src/demo/parser.py", "function": "parse_value", "line": 1}

    scope = workflow_writer._validated_writer_scope(spec, opportunity, inventory)

    assert scope.source_target == "reference/src/demo/parser.py"
    assert "reference/src/demo/parser.py" in scope.readable
    assert "candidate/src/demo/parser.py" in scope.writable
    detail = root / "runs/bundle/discovery-evidence/members/example/index.json"
    detail.parent.mkdir(parents=True)
    detail.write_text('{"measurement": 1}')
    jail = Jail(root, list(scope.readable), list(scope.writable))
    assert json.loads(jail.read(detail.relative_to(root).as_posix())["content"]) == {"measurement": 1}
    with pytest.raises(PermissionError):
        jail.resolve("runs/bundle/frozen-workloads.json")


def test_fresh_writer_linux_sandbox_does_not_require_its_future_native_contract(tmp_path, monkeypatch):
    from harness import sandbox as sandbox_module

    task = tmp_path / "task"
    for relative, content in {
        "OPTIMIZING.md": "Preserve parsing behavior.",
        "reference/src/demo/parser.py": "def parse_value(text):\n    return text\n",
        "candidate/src/demo/parser.py": "def parse_value(text):\n    return text\n",
        "candidate/native/Cargo.toml": "[package]\nname = 'demo'\n",
        "candidate/native/src/lib.rs": "",
        "candidate/tests/test_parser.py": "def test_parse(): pass\n",
        "runs/bundle/worker-workloads.json": "{}",
        "runs/bundle/worker-baseline.json": "{}",
        "runs/bundle/discovery-evidence/index.json": "{}",
        "runs/bundle/native-smoke.json": "{}",
    }.items():
        path = task / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    spec = SimpleNamespace(root=task, reference="reference", candidate="candidate",
        import_root="src", adapter={"package": "demo", "modules": ["demo"], "test_roots": ["tests"]},
        tests=["tests/test_parser.py"])
    scope = workflow_writer._validated_writer_scope(spec,
        {"file": "src/demo/parser.py", "function": "parse_value", "line": 1},
        [{"id": "src/demo/parser.py::parse_value::1"}])
    controller = tmp_path / "controller"
    for name in (".venv", ".toolchain"):
        (controller / name).mkdir(parents=True)
    monkeypatch.setattr(sandbox_module, "ROOT", controller)
    monkeypatch.setattr(sandbox_module.platform, "system", lambda: "Linux")
    monkeypatch.setattr(sandbox_module.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(sandbox_module.shutil, "which", lambda _name: "/usr/bin/bwrap")
    readable = [task / path for path in scope.readable]

    sandbox_module.LinuxSandbox(task, readable, [], task / "runs/sandbox/worker")

    assert not (task / "runs/bundle/candidate-native-call-contract.json").exists()
    # Missing pinned inputs must still fail closed.
    (task / "runs/bundle/worker-baseline.json").unlink()
    with pytest.raises(RuntimeError, match="required sandbox input is missing: .*worker-baseline.json"):
        sandbox_module.LinuxSandbox(task, readable, [], task / "runs/sandbox/worker")


def test_native_call_diagnostics_compare_observed_totals_with_frozen_contract():
    manifest = {"workloads": [
        {"id": "escaped", "native_required": True, "native_calls_per_call": 3},
        {"id": "unterminated", "native_required": True, "native_calls_per_call": 0},
        {"id": "fallback", "native_required": False, "native_calls_per_call": 0},
    ]}
    observed = {
        "escaped": [{"delta": 18, "expected": 27,
                     "observed_calls_per_invocation": 2, "timed_invocations": 9}],
        "unterminated": [{"delta": 9, "expected": 0,
                           "observed_calls_per_invocation": 1, "timed_invocations": 9}],
        "fallback": [{"delta": 0, "expected": 0,
                      "observed_calls_per_invocation": 0, "timed_invocations": 9}],
    }

    assert _native_call_diagnostics(observed, manifest) == [
        {"workload_id": "escaped", "timed_repetition": 1,
         "required_calls_per_public_invocation": 3,
         "observed_calls_across_timing_batches": 18,
         "observed_calls_per_invocation": 2, "timed_invocations": 9,
         "controller_required_total": 27, "reported_expected_total": 27},
        {"workload_id": "unterminated", "timed_repetition": 1,
         "required_calls_per_public_invocation": 0,
         "observed_calls_across_timing_batches": 9,
         "observed_calls_per_invocation": 1, "timed_invocations": 9,
         "controller_required_total": 0, "reported_expected_total": 0},
    ]


def test_writer_recovery_receives_failed_commands_without_unbounded_read_history():
    from harness.project_writer import _writer_recovery_receipts
    events = [
        {"kind": "message", "payload": {"session": "project-writer-0", "message": {
            "role": "assistant", "content": [{"type": "tool_use", "id": "suite", "name": "run_cmd",
                "input": {"command_id": "mapped_tests", "selector": "candidate/tests/test_value.py"}}]}}},
        {"kind": "tool_result", "payload": {"session": "project-writer-0", "id": "read",
            "name": "read_file", "receipt": {"is_error": False, "value": "large source" * 10000}}},
        {"kind": "tool_result", "payload": {"session": "project-writer-0", "id": "suite", "name": "run_cmd",
            "receipt": {"is_error": False, "value": {"returncode": 1, "passed": False,
                "output": "first failure" + "x" * 10000 + "final summary", "argv": ["omitted huge command"]}}}}]

    receipts = _writer_recovery_receipts(events)

    assert len(receipts) == 1
    assert receipts[0]["command"] == {"command_id": "mapped_tests", "selector": "candidate/tests/test_value.py"}
    assert receipts[0]["evidence"]["passed"] is False
    assert receipts[0]["evidence"]["output"].startswith("first failure")
    assert receipts[0]["evidence"]["output"].endswith("final summary")
    assert len(json.dumps(receipts)) < 7000
    assert len(_writer_recovery_receipts(events * 20)) == 8


def test_writer_recovery_blocks_unchanged_retries_after_repeated_test_timeouts():
    from harness.project_writer import _writer_recovery_constraints

    def attempt(identifier, selector, *, timed_out=False, returncode=0):
        return [
            {"kind": "message", "payload": {"session": "project-writer-recovery-1", "message": {
                "role": "assistant", "content": [{"type": "tool_use", "id": identifier,
                    "name": "run_cmd", "input": {"command_id": "mapped_tests", "selector": selector}}]}}},
            {"kind": "tool_result", "payload": {"session": "project-writer-recovery-1", "id": identifier,
                "name": "run_cmd", "receipt": {"is_error": False, "value": {
                    "returncode": returncode, "timed_out": timed_out, "passed": returncode == 0}}}},
        ]

    events = (attempt("first", "candidate/tests/test_data.py", timed_out=True, returncode=-9) +
              attempt("second", "candidate/tests/test_data.py", timed_out=True, returncode=-9) +
              attempt("pass", "candidate/tests/test_error.py"))

    constraints = _writer_recovery_constraints(events)

    assert constraints == [{"command": {"command_id": "mapped_tests",
        "selector": "candidate/tests/test_data.py"}, "attempts": 2, "failures": 2, "timeouts": 2,
        "returncodes": [-9, -9], "last_passed": False}]


def test_writer_recovery_drops_resolved_failure_from_retry_constraints():
    from harness.project_writer import _writer_recovery_constraints

    events = [
        {"kind": "message", "payload": {"session": "project-writer-0", "message": {
            "role": "assistant", "content": [{"type": "tool_use", "id": "failed", "name": "run_cmd",
                "input": {"command_id": "mapped_tests", "selector": "candidate/tests/test_data.py"}}]}}},
        {"kind": "tool_result", "payload": {"session": "project-writer-0", "id": "failed", "name": "run_cmd",
            "receipt": {"is_error": False, "value": {"returncode": 1, "timed_out": False, "passed": False}}}},
        {"kind": "message", "payload": {"session": "project-writer-recovery-1", "message": {
            "role": "assistant", "content": [{"type": "tool_use", "id": "passed", "name": "run_cmd",
                "input": {"command_id": "mapped_tests", "selector": "candidate/tests/test_data.py"}}]}}},
        {"kind": "tool_result", "payload": {"session": "project-writer-recovery-1", "id": "passed", "name": "run_cmd",
            "receipt": {"is_error": False, "value": {"returncode": 0, "timed_out": False, "passed": True}}}},
    ]

    assert _writer_recovery_constraints(events) == []


def test_writer_recovery_receives_compact_performance_failure_evidence():
    summary = _performance_recovery_summary({"passed": False,
        "outputs_equivalent": True, "native_calls_verified": True,
        "native_call_diagnostics": [], "comparison": {
            "regressions": ["many-items"], "accepted_metrics": [{"workload": "large"}],
            "cases": [{"id": "many-items", "role": "primary", "speedup": .74,
                       "speedup_ci95": [.64, .93], "regression_supported": True,
                       "samples_ns": list(range(9))}]}})

    assert summary["regressions"] == ["many-items"]
    assert summary["cases"] == [{"id": "many-items", "role": "primary", "speedup": .74,
        "speedup_ci95": [.64, .93], "reference_median_ns": None,
        "candidate_median_ns": None, "regression_supported": True,
        "regression_status": None}]
    assert "samples_ns" not in summary["cases"][0]
    assert _performance_recovery_summary({"passed": True}) is None


def test_workload_call_contract_allows_bounded_counts_above_one_thousand():
    workload = {"schema_version": 1, "workloads": [{"id": "many", "module": "demo",
        "function": "parse", "role": "primary", "args": [], "kwargs": {},
        "native_calls_per_call": 1001, "native_required": True, "case": "valid"}]}

    assert validate_workloads(workload)["workloads"][0]["native_calls_per_call"] == 1001
    workload["workloads"][0]["native_calls_per_call"] = 10_001
    with pytest.raises(ValueError, match="0 to 10000"):
        validate_workloads(workload)


@pytest.mark.parametrize("module_file, layout", [("demo.py", None), ("code/demo.py", "single-module")])
def test_candidate_fingerprint_accepts_single_module_layout(tmp_path, module_file, layout):
    task = tmp_path / "task"
    source = task / "candidate" / module_file
    source.parent.mkdir(parents=True)
    source.write_text("def value(): return 1\n")
    imports = {"root": ".", "source_files": [module_file]}
    if layout is not None:
        imports["layout"] = layout
    (task / "project.json").write_text(json.dumps({"contract": {
        "imports": imports,
        "worker": {"source_roots": ["demo"], "native_outputs": []}}}))

    digest = _candidate_output_fingerprint(task)

    assert isinstance(digest, str)
    assert len(digest) == 64
    source.write_text("def value(): return 2\n")
    assert _candidate_output_fingerprint(task) != digest


@pytest.mark.parametrize("traceback_length", [0, 780, 1800])
def test_import_verification_error_preserves_isolated_interpreter_output(traceback_length):
    error = _import_verification_error(SimpleNamespace(
        returncode=1, timed_out=False, output=("Traceback (most recent call last):\n" +
            "x" * traceback_length + "\nImportError: bad ABI\n")))

    assert "exit=1" in error
    assert "ImportError: bad ABI" in error


def test_benchmark_reuses_checked_wheel_and_rejects_artifact_tampering(tmp_path, monkeypatch):
    task = tmp_path / "task"
    candidate = task / "candidate/demo.py"
    candidate.parent.mkdir(parents=True)
    candidate.write_text("def value(): return 1\n")
    (task / "project.json").write_text(json.dumps({"contract": {
        "imports": {"root": "."},
        "worker": {"source_roots": ["demo"], "native_outputs": []}}}))
    wheel = task / "demo.whl"
    wheel.write_bytes(b"verified final wheel")
    site = task / "installed"
    site.mkdir()
    installed = site / "demo.py"
    installed.write_bytes(candidate.read_bytes())
    checks = ProjectChecks(task, SimpleNamespace(scratch=task / "scratch"), [], 30, 2000)
    checks.final_wheel, checks.installed_site = wheel, site
    checks.candidate_fingerprint = _candidate_output_fingerprint(task)
    receipt = {"final_wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
               "installation": {"site_sha256": workflow_package.installed_site_hash(site)}}
    checks.wheel_receipt = receipt
    builds = []
    monkeypatch.setattr(checks, "run", lambda command: builds.append(command) or {"new_build": True})

    assert checks.ensure_wheel() is receipt
    assert builds == []
    wheel.write_bytes(b"replacement")
    with pytest.raises(ValueError, match="changed after its verified build"):
        checks.ensure_wheel()
    wheel.write_bytes(b"verified final wheel")
    installed.write_text("tampered installed library\n")
    with pytest.raises(ValueError, match="changed after its verified build"):
        checks.ensure_wheel()
    installed.write_bytes(candidate.read_bytes())
    candidate.write_text("def value(): return 2\n")
    assert checks.ensure_wheel() == {"new_build": True}
    assert builds == ["wheel"]


def test_research_plan_binding_rejects_stale_or_modified_evidence():
    identity = {"source_hash": "source", "workload_hash": "workloads"}
    recorded = {**identity, "plan_hash": "plan-a"}

    assert _research_plan_binding_matches(recorded, identity, "plan-a")
    assert not _research_plan_binding_matches(recorded, identity, "plan-b")
    assert not _research_plan_binding_matches(recorded, {**identity, "workload_hash": "other"}, "plan-a")
    assert not _research_plan_binding_matches(None, identity, "plan-a")


def test_project_checks_rejects_tests_against_stale_candidate_wheel(tmp_path):
    task = tmp_path / "task"
    (task / "candidate/src/sqlparse").mkdir(parents=True)
    (task / "candidate/native/src").mkdir(parents=True)
    (task / "project.json").write_text(json.dumps({"contract": {"imports": {"root": "src"}, "worker": {
        "source_roots": ["sqlparse"],
        "native_outputs": ["candidate/native/Cargo.toml", "candidate/native/Cargo.lock",
                           "candidate/native/src/lib.rs"]}}}))
    (task / "candidate/src/sqlparse/lexer.py").write_text("def get_tokens(): return 'old'\n")
    for relative in ("candidate/native/Cargo.toml", "candidate/native/Cargo.lock",
                     "candidate/native/src/lib.rs"):
        path = task / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("locked\n")
    checks = ProjectChecks(task, SimpleNamespace(scratch=task / "scratch"),
                           ["candidate/tests/test_value.py"], 30, 2000)
    checks.final_wheel = task / "candidate.whl"
    checks.candidate_fingerprint = _candidate_output_fingerprint(task)
    (task / "candidate/src/sqlparse/lexer.py").write_text("def get_tokens(): return 'new'\n")

    result = checks.run("mapped_tests", selectors=["candidate/tests/test_value.py"])

    assert result["returncode"] == 125
    assert "rebuild the wheel" in result["output"]


def test_project_checks_batches_approved_test_files_in_one_run(tmp_path, monkeypatch):
    task = tmp_path / "task"
    (task / "candidate/native").mkdir(parents=True)
    (task / "project.json").write_text(json.dumps({"adapter": {}, "contract": {
        "imports": {"root": ".", "modules": []},
        "worker": {"source_roots": [], "native_outputs": []},
        "tests": {"runner": "pytest", "files": ["tests/test_a.py", "tests/test_b.py"],
                  "roots": [], "config": None}}}))
    checks = ProjectChecks(task, SimpleNamespace(scratch=task / "scratch"),
        ["candidate/tests/test_a.py", "candidate/tests/test_b.py"], 30, 2000)
    checks.final_wheel = task / "candidate.whl"
    checks.final_wheel.write_bytes(b"candidate wheel")
    checks.candidate_fingerprint = _candidate_output_fingerprint(task)
    monkeypatch.setattr(workflow_checks, "toolchain_for", lambda *args: SimpleNamespace(
        cargo="cargo", python="python", rust_toolchain="stable", target="x86_64-unknown-linux-gnu"))
    monkeypatch.setattr(project_workflow, "toolchain_for", lambda *args: SimpleNamespace(
        cargo="cargo", python="python", rust_toolchain="stable", target="x86_64-unknown-linux-gnu"))
    captured = {}

    def run_tests(_task, contract, *_args, **_kwargs):
        captured["files"] = contract["tests"]["files"]
        return {"passed": True, "returncode": 0, "output": "passed", "seconds": .2,
                "elapsed_seconds": .25, "environment_setup_seconds": .05,
                "test_process_seconds": .2,
                "timed_out": False, "runner": "pytest", "tests": contract["tests"]["files"]}

    monkeypatch.setattr(workflow_checks, "run_project_tests", run_tests)
    result = checks.run("mapped_tests", selectors=[
        "candidate/tests/test_a.py", "candidate/tests/test_b.py"])

    assert captured["files"] == ["tests/test_a.py", "tests/test_b.py"]
    assert result["returncode"] == 0
    assert result["elapsed_seconds"] >= result["subprocess_seconds"]
    assert "setup_seconds" in result


def test_project_checks_accepts_raw_contract_paths_and_controller_seen_node_ids(tmp_path, monkeypatch):
    task = tmp_path / "task"
    (task / "candidate/native").mkdir(parents=True)
    source_test = "simplejson/tests/test_value.py"
    observed_node = "_portlab_upstream_tests/" + source_test + "::test_value"
    (task / "project.json").write_text(json.dumps({"adapter": {}, "contract": {
        "imports": {"root": ".", "modules": ["simplejson"]},
        "worker": {"source_roots": [], "native_outputs": []},
        "tests": {"runner": "pytest", "files": [source_test], "roots": [], "config": None}}}))
    checks = ProjectChecks(task, SimpleNamespace(scratch=task / "scratch"),
        [source_test], 30, 2000)
    checks.final_wheel = task / "candidate.whl"
    checks.final_wheel.write_bytes(b"candidate wheel")
    checks.candidate_fingerprint = _candidate_output_fingerprint(task)
    monkeypatch.setattr(workflow_checks, "toolchain_for", lambda *args: SimpleNamespace(
        cargo="cargo", python="python", rust_toolchain="stable", target="x86_64-unknown-linux-gnu"))
    monkeypatch.setattr(project_workflow, "toolchain_for", lambda *args: SimpleNamespace(
        cargo="cargo", python="python", rust_toolchain="stable", target="x86_64-unknown-linux-gnu"))
    captured = []

    def run_tests(_task, contract, *_args, **_kwargs):
        captured.append(contract)
        failures = ([{"node_id": observed_node}] if len(captured) == 1 else [])
        return {"passed": not failures, "returncode": 1 if failures else 0, "output": "test result",
                "seconds": .2, "timed_out": False, "runner": "pytest", "tests": contract["tests"]["files"],
                "failures": failures}

    monkeypatch.setattr(workflow_checks, "run_project_tests", run_tests)
    checks.run("mapped_tests", selector=source_test)
    assert captured[0]["tests"]["files"] == [source_test]
    assert observed_node in checks.approved_node_ids

    checks.run("mapped_tests", selector=source_test, test_ids=[observed_node])

    assert captured[1]["tests"]["files"] == [source_test]
    assert captured[1]["tests"]["arguments"] == [observed_node]


def test_project_checks_rejects_conflicting_or_invalid_test_selectors(tmp_path):
    checks = ProjectChecks(tmp_path, SimpleNamespace(scratch=tmp_path / "scratch"),
                           ["candidate/tests/test_a.py"], 30, 2000)
    with pytest.raises(ValueError, match="not both"):
        checks.run("mapped_tests", selector="candidate/tests/test_a.py",
                   selectors=["candidate/tests/test_a.py"])
    with pytest.raises(ValueError, match="unique"):
        checks.run("mapped_tests", selectors=[])
    with pytest.raises(ValueError, match="unique"):
        checks.run("mapped_tests", selectors=["candidate/tests/test_a.py"] * 2)
    with pytest.raises(ValueError, match="approved"):
        checks.run("mapped_tests", selectors=["candidate/tests/../outside.py"])


@pytest.mark.parametrize("source_test,staged_test", [
    ("tests/test_a.py", "tests/test_a.py"),
    ("demo/tests/test_a.py", "_portlab_upstream_tests/demo/tests/test_a.py"),
])
def test_project_checks_allows_only_controller_approved_exact_pytest_ids(
        tmp_path, monkeypatch, source_test, staged_test):
    task = tmp_path / "task"
    (task / "candidate/native").mkdir(parents=True)
    (task / "project.json").write_text(json.dumps({"adapter": {}, "contract": {
        "imports": {"root": ".", "modules": ["demo"]},
        "worker": {"source_roots": [], "native_outputs": []},
        "tests": {"runner": "pytest", "files": [source_test, "tests/test_b.py"],
                  "roots": [], "config": None}}}))
    selector = "candidate/" + source_test
    checks = ProjectChecks(task, SimpleNamespace(scratch=task / "scratch"),
        [selector, "candidate/tests/test_b.py"], 30, 2000,
        approved_node_ids={source_test + "::test_case", "tests/test_b.py::test_other"})
    checks.final_wheel = task / "candidate.whl"
    checks.final_wheel.write_bytes(b"candidate wheel")
    checks.candidate_fingerprint = _candidate_output_fingerprint(task)
    monkeypatch.setattr(workflow_checks, "toolchain_for", lambda *args: SimpleNamespace(
        cargo="cargo", python="python", rust_toolchain="stable", target="x86_64-unknown-linux-gnu"))
    monkeypatch.setattr(project_workflow, "toolchain_for", lambda *args: SimpleNamespace(
        cargo="cargo", python="python", rust_toolchain="stable", target="x86_64-unknown-linux-gnu"))
    captured = {}

    def run_tests(_task, contract, *_args, **_kwargs):
        captured["arguments"] = contract["tests"]["arguments"]
        return {"passed": True, "returncode": 0, "output": "passed", "seconds": .2,
                "timed_out": False, "runner": "pytest", "tests": contract["tests"]["files"]}

    monkeypatch.setattr(workflow_checks, "run_project_tests", run_tests)
    checks.run("mapped_tests", selector=selector, test_ids=[source_test + "::test_case"])
    assert captured["arguments"] == [staged_test + "::test_case"]
    with pytest.raises(ValueError, match="controller-collected"):
        checks.run("mapped_tests", selector=selector, test_ids=[source_test + "::invented"])
    with pytest.raises(ValueError, match="belong to a selected"):
        checks.run("mapped_tests", selector=selector, test_ids=["tests/test_b.py::test_other"])


def test_writer_prompt_context_keeps_selected_evidence_without_duplicate_hotspots():
    row = {"id": "hotspot", "file": "pkg/parser.py", "primary_share": .3,
           "workloads": [{"id": "primary", "calls": 10}], "tests": ["tests/test_parser.py"],
           "test_node_ids": ["test_parser::case"], "test_node_ids_sha256": "digest"}
    packet = {"id": "packet", "unit_kind": "subtree", "member_ids": ["hotspot"],
              "selection": "selected", "relative_gain": .2}
    plan = {"tasks": [packet]}
    metadata = {"environment_lock": {"sha256": "lock", "artifacts": [{"name": "large"}]},
                "contract": {"tests": {"files": ["tests/test_parser.py"]}}}

    compact_metadata, opportunities, tasks = _writer_prompt_context(metadata, [row], plan)

    assert opportunities == [{key: value for key, value in row.items()
                              if key not in {"test_node_ids", "test_node_ids_sha256"}}]
    assert tasks == [packet]
    assert compact_metadata["environment_lock"] == {"sha256": "lock", "artifact_count": 1}


def _packet_eligibility(eligible=True, seconds=0.2, gain=0.1, reasons=()):
    return {"eligible": eligible, "reasons": list(reasons),
            "primary_sample_seconds": seconds, "net_gain_seconds": gain}


def test_writer_regions_keep_connected_members_in_one_packet():
    members = [{"id": name, "file": module, "function": name, "qualname": name, "line": 1,
                "primary_share": 1.0}
               for name, module in (("a", "pkg/a.py"), ("b", "pkg/b.py"),
                                    ("c", "pkg/a.py"), ("d", "pkg/c.py"))]
    eligibility = _packet_eligibility()
    plan = {"function_inventory": members, "tasks": [
        {"id": "first", "member_ids": ["a", "b", "c"], "reachable": True,
         "objective": "span modules", "operation": "processing", "measured_seconds": 3},
        {"id": "second", "member_ids": ["d"], "reachable": True,
         "objective": "module c", "operation": "processing", "measured_seconds": 1},
        {"id": "overlap", "member_ids": ["a"], "reachable": True,
         "objective": "shared member", "operation": "processing", "measured_seconds": 1}]}
    regions = workflow_writer._ranked_writer_regions(plan)
    assert [row["writer_member_ids"] for row in regions] == [["a", "b", "c"], ["d"], ["a"]]
    assert [row["writer_task_id"] for row in regions] == ["first", "second", "overlap"]
    assert workflow_writer._exact_task_outputs(
        ["pkg/a.py", "pkg/b.py"], "first") == (
            "candidate/pkg/a.py", "candidate/pkg/b.py", "candidate/native/src/lib.rs",
            "candidate/native/src/boundary_first.rs")


def test_writer_regions_skip_packets_without_timed_primary_coverage():
    member = {"id": "setup", "file": "pkg/a.py", "function": "setup", "qualname": "setup",
              "line": 1, "primary_share": 0.0}
    plan = {"function_inventory": [member],
            "tasks": [{"id": "setup-only", "member_ids": ["setup"], "reachable": False,
                       "measured_seconds": 0}]}
    assert workflow_writer._ranked_writer_regions(plan) == []


def test_sampled_only_packets_reach_the_writer_queue_and_malformed_plans_block():
    member = {"id": "pkg/a.py::match::1", "file": "pkg/a.py", "function": "match",
              "qualname": "match", "line": 1, "primary_share": 0.0, "sampled_only": True}
    eligibility = _packet_eligibility()
    plan = {"schema": DISCOVERY_SCHEMA, "decision_state": "actionable",
            "function_inventory": [member],
            "tasks": [{"id": "sampled", "member_ids": [member["id"]], "reachable": True,
                       "objective": "sampled match", "operation": "processing",
                       "measured_seconds": 0.2}]}
    regions = workflow_writer._ranked_writer_regions(plan)
    assert regions[0]["writer_task_id"] == "sampled"
    assert regions[0]["primary_share"] == 0.0
    malformed = {"schema": DISCOVERY_SCHEMA, "decision_state": "actionable",
                 "function_inventory": [member],
                 "tasks": [{"id": "broken", "member_ids": ["missing"], "reachable": True}]}
    assert workflow_writer._ranked_writer_regions(malformed) == []
    blocker = _eligibility_inconsistency(malformed, [])
    assert blocker["blocker"]["code"] == "empty-actionable-queue"


def test_operation_search_advances_after_its_allowance(tmp_path):
    inventory = [{"file": "pkg/a.py", "function": "a"},
                 {"file": "pkg/b.py", "function": "b"}]
    state = {"no_gain_streak": 1, "completed_regions": [],
             "search_measurements": [{"region_id": "pkg/a.py::a"}] * 4}
    assert _search_round_action(state, inventory, "pkg/a.py::a", 3) == "next"
    _complete_ranked_region_and_advance(tmp_path / "state.json", state,
        inventory, "pkg/a.py::a", "incumbent_unchanged")
    assert state["no_gain_streak"] == 0
    assert _search_round_action(state, inventory, "pkg/b.py::b", 3) == "continue"
    state["search_measurements"].extend([{"region_id": "pkg/b.py::b"}] * 4)
    assert _search_round_action(state, inventory, "pkg/b.py::b", 3) == "stop"
    state["best_wheel_sha256"] = "retained"
    assert _search_round_action(state, inventory, "pkg/b.py::b", 3) == "review"


def test_serial_packet_primary_winner_gets_one_bounded_regression_repair():
    region = "pkg/a.py::a"
    inventory = [{"file": "pkg/a.py", "function": "a"}]
    receipt = {"region_id": region, "gain": False, "outputs_equivalent": True,
        "native_calls_verified": True, "comparison": {
            "overall": {"speedup_ci95": [1.24, 1.26]},
            "regressions": ["short-input"], "timing_calibration_incomplete": []}}
    state = {"serial_packets": True, "no_gain_streak": 2, "rounds": [receipt]}
    assert workflow_state._needs_regression_repair(state, region, 3)
    assert _search_round_action(state, inventory, region, 3) == "continue"
    assert not workflow_state._needs_regression_repair(state, region, 1)
    state["rounds"].append(copy.deepcopy(receipt))
    assert not workflow_state._needs_regression_repair(state, region, 3)
    assert _search_round_action(state, inventory, region, 3) == "continue"
    state["search_measurements"] = [{"region_id": region}] * 4
    assert _search_round_action(state, inventory, region, 3) == "stop"


@pytest.mark.parametrize("change", ["incorrect", "unverified", "no-primary-gain", "uncalibrated"])
def test_serial_packet_regression_repair_requires_verified_primary_gain(change):
    receipt = {"region_id": "region", "outputs_equivalent": True,
        "native_calls_verified": True, "comparison": {
            "overall": {"speedup_ci95": [1.24, 1.26]}, "regressions": ["short-input"]}}
    if change == "incorrect":
        receipt["outputs_equivalent"] = False
    elif change == "unverified":
        receipt["native_calls_verified"] = False
    elif change == "no-primary-gain":
        receipt["comparison"]["overall"]["speedup_ci95"] = [.99, 1.02]
    else:
        receipt["comparison"]["timing_calibration_incomplete"] = ["primary"]
    assert not workflow_state._needs_regression_repair(
        {"serial_packets": True, "rounds": [receipt]}, "region", 3)


def test_smoke_reports_bounded_output_difference_and_does_not_claim_boundary_verified():
    baseline = {"results": [{"id": "case", "result": {"value": ["a", "expected"]}}]}
    candidate = {"results": [{"id": "case", "result": {"value": ["a", "actual"]},
                               "native_timed_calls": {"delta": 0}}]}
    report = workflow_checks._candidate_correctness_smoke_gate(candidate, baseline,
        {"workloads": [{"id": "case", "native_required": True}]})
    assert not report["passed"]
    assert report["native_boundary_verification"].startswith("deferred")
    assert "native_calls_verified" not in report
    assert report["output_mismatches"] == [{"workload_id": "case", "path": ["value", 1],
        "expected": '"expected"', "actual": '"actual"'}]


def test_writer_workloads_expose_real_constraints_without_placeholder_counts():
    manifest = {"schema_version": 1, "workloads": [
        {"id": "split", "args": ["select 1"], "role": "primary", "native_required": True,
         "native_calls_per_call": 1},
        {"id": "fallback", "args": [None], "role": "regression", "native_required": False,
         "native_calls_per_call": 0}]}
    view = workflow_writer._writer_workload_context(manifest)
    assert "zero is allowed" in view["workloads"][0]["native_call_constraint"]
    assert view["workloads"][1]["native_call_constraint"].startswith("must be zero")
    assert all("native_required" not in row and "native_calls_per_call" not in row
               for row in view["workloads"])
    assert manifest["workloads"][0]["native_required"] is True
    assert view["workloads"][0]["args"] == manifest["workloads"][0]["args"]


def test_writer_scope_requires_canonical_discovery_inventory(tmp_path):
    root = tmp_path / "project"
    source = root / "reference/src/demo/parser.py"
    source.parent.mkdir(parents=True)
    source.write_text("def parse_value(text):\n    return text\n")
    spec = SimpleNamespace(root=root, reference="reference", candidate="candidate",
                           import_root="src", adapter={"package": "demo", "modules": ["demo"]},
                           tests=[])
    inventory = [{"id": "src/demo/parser.py::parse_value::1"}]
    opportunity = {"file": "src/demo/parser.py", "function": "parse_value", "line": 1}

    with pytest.raises(ValueError, match="discovery function inventory"):
        workflow_writer._validated_writer_scope(spec, opportunity, [])
    opportunity["id"] = "src/demo/parser.py::unmeasured::1"
    with pytest.raises(ValueError, match="discovery function inventory"):
        workflow_writer._validated_writer_scope(spec, opportunity, inventory)


from harness.store import Store


def test_implementation_review_uses_pristine_source_and_prompt_scoped_session(tmp_path):
    task = tmp_path / "task"
    reference = task / "reference/segno/encoder.py"
    reference.parent.mkdir(parents=True)
    reference.write_text("def mask_scores(matrix): return sum(matrix)\n")
    assert _pristine_review_source(task, "reference/segno/encoder.py") == reference.read_text()
    with pytest.raises(ValueError, match="unsafe"):
        _pristine_review_source(task, "reference/../../outside.py")
    assert _implementation_review_session("review A") == _implementation_review_session("review A")
    assert _implementation_review_session("review A") != _implementation_review_session("review B")


def test_cumulative_candidate_native_counts_sum_retained_regions_per_workload():
    manifest = {"schema_version": 1, "workloads": [
        {"id": "legacy", "role": "primary", "case": "valid", "module": "demo",
         "function": "run", "args": [], "kwargs": {}, "native_required": True,
         "native_calls_per_call": 1},
        {"id": "modern", "role": "primary", "case": "valid", "module": "demo",
         "function": "run", "args": [], "kwargs": {}, "native_required": True,
         "native_calls_per_call": 1},
        {"id": "fallback", "role": "regression", "case": "fallback", "module": "demo",
         "function": "run", "args": [], "kwargs": {}, "native_required": False,
         "native_calls_per_call": 0}]}
    regions = [
        {"candidate_helper_calls_per_public_call": {"legacy": 0, "modern": 1, "fallback": 0}},
        {"candidate_helper_calls_per_public_call": {"legacy": 1, "modern": 0, "fallback": 0}},
    ]

    candidate = _candidate_manifest_for_regions(manifest, regions)

    assert [(item["id"], item["native_calls_per_call"]) for item in candidate["workloads"]] == [
        ("legacy", 1), ("modern", 1), ("fallback", 0)]


def test_candidate_native_contract_is_bound_to_reviewed_retained_regions(tmp_path):
    project_root = tmp_path / "project"
    (project_root / "runs/bundle").mkdir(parents=True)
    task_root = tmp_path / "task"
    (task_root / "runs/bundle").mkdir(parents=True)
    spec = SimpleNamespace(root=str(project_root))
    manifest = {"schema_version": 1, "workloads": [
        {"id": "legacy", "role": "primary", "case": "valid", "module": "demo",
         "function": "run", "args": [], "kwargs": {}, "native_required": True,
         "native_calls_per_call": 1},
        {"id": "modern", "role": "primary", "case": "valid", "module": "demo",
         "function": "run", "args": [], "kwargs": {}, "native_required": True,
         "native_calls_per_call": 1},
        {"id": "fallback", "role": "regression", "case": "fallback", "module": "demo",
         "function": "run", "args": [], "kwargs": {}, "native_required": False,
         "native_calls_per_call": 0}]}
    regions = [
        {"file": "demo.py", "line": 5, "function": "modern",
         "candidate_helper_calls_per_public_call": {"legacy": 0, "modern": 1, "fallback": 0}},
        {"file": "demo.py", "line": 20, "function": "legacy",
         "candidate_helper_calls_per_public_call": {"legacy": 1, "modern": 0, "fallback": 0}},
    ]
    frozen_hash = "frozen-input-hash"
    (project_root / "runs/bundle/research-plan.json").write_text(
        json.dumps({"opportunities": regions}))
    region_ids = sorted(_stable_region_id(item) for item in regions)
    record = {"schema_version": 1, "workload_hash": frozen_hash,
        "region_ids": region_ids,
        "regions": [{"region_id": _stable_region_id(item), "file": item["file"],
            "line": item["line"], "function": item["function"],
            "calls": item["candidate_helper_calls_per_public_call"]} for item in regions],
        "cumulative_calls": {"legacy": 1, "modern": 1, "fallback": 0}}
    record["sha256"] = hashlib.sha256(json.dumps(record, sort_keys=True,
        separators=(",", ":")).encode()).hexdigest()
    (task_root / "runs/bundle/candidate-native-call-contract.json").write_text(json.dumps(record))

    candidate, verified = _load_candidate_native_manifest(spec, task_root, manifest, frozen_hash)

    assert verified["sha256"] == record["sha256"]
    assert {item["id"]: item["native_calls_per_call"] for item in candidate["workloads"]} == {
        "legacy": 1, "modern": 1, "fallback": 0}
    record["cumulative_calls"]["legacy"] = 2
    (task_root / "runs/bundle/candidate-native-call-contract.json").write_text(json.dumps(record))
    with pytest.raises(ValueError, match="stale or changed"):
        _load_candidate_native_manifest(spec, task_root, manifest, frozen_hash)


def test_mapped_tests_mount_and_import_pinned_project_test_dependencies(tmp_path, monkeypatch):
    task = tmp_path / "task"
    test = task / "candidate/tests/test_sample.py"
    test.parent.mkdir(parents=True)
    test.write_text("def test_sample(): pass\n")
    (task / "project.json").write_text(json.dumps({"adapter": {
        "test_roots": ["tests"], "import_root": ".", "module_name": "sample"}}))
    installed = task / "runs/installed-site"
    installed.mkdir(parents=True)
    dependencies = tmp_path / "pinned-test-deps"
    (dependencies / "png").mkdir(parents=True)

    observed = {}

    def fake_project_tests(task, contract, wheel, artifacts, sandbox, tree, timeout=900):
        observed["contract"] = contract
        observed["wheel"] = wheel
        observed["tree"] = tree
        observed["timeout"] = timeout
        return {"returncode": 0, "output": "ok", "timed_out": False,
                "runner": "pytest", "tests": contract["tests"]["files"],
                "installer": "pip-24.2", "passed": True, "count": 4, "executed": 4,
                "seconds": 0.12, "provenance": {"sample": [str(installed / "sample.py")]},
                "installed_site": str(installed), "python": str(installed / "bin/python"),
                "blocker": None}

    class FakeSandbox:
        def __init__(self, scratch):
            self.scratch = scratch

        def preflight(self):
            pass

        def run(self, argv, **kwargs):
            observed["argv"] = argv
            observed["env"] = kwargs["extra_env"]
            return SimpleNamespace(argv=argv, returncode=0, output="", seconds=0.01,
                                   timed_out=False)

    def fake_sandbox_for(root, readable, writable, scratch):
        observed["readable"] = readable
        return FakeSandbox(scratch)

    monkeypatch.setattr(workflow_checks, "sandbox_for", fake_sandbox_for)
    monkeypatch.setattr(workflow_review, "sandbox_for", fake_sandbox_for)
    monkeypatch.setattr(project_workflow, "sandbox_for", fake_sandbox_for)
    monkeypatch.setattr(workflow_checks, "run_project_tests", fake_project_tests)
    checks = ProjectChecks(task, SimpleNamespace(scratch=task / "scratch"),
                           ["candidate/tests/test_sample.py"], 30, 2000,
                           test_dependencies=dependencies)
    checks.installed_site = installed
    checks.final_wheel = task / "final.whl"
    checks.final_wheel.write_bytes(b"candidate wheel")

    result = checks.run("mapped_tests")

    assert result["returncode"] == 0
    assert result["passed"] is True
    assert result["count"] == result["executed"] == 4
    assert result["seconds"] == 0.12
    assert result["provenance"] == {"sample": [str(installed / "sample.py")]}
    assert result["installed_site"] == str(installed)
    assert result["candidate_wheel_sha256"] == hashlib.sha256(checks.final_wheel.read_bytes()).hexdigest()
    assert observed["tree"] == "candidate"
    assert observed["wheel"] == checks.final_wheel
    assert observed["timeout"] == 900
    assert observed["contract"]["tests"]["files"] == ["tests/test_sample.py"]


def project_source(tmp_path):
    source = tmp_path / "demo"
    package = source / "demo"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("def value(x):\n    return x + 1\n")
    tests = source / "tests"
    tests.mkdir()
    (tests / "test_value.py").write_text("def test_value():\n    from demo import value\n    assert value(1) == 2\n")
    (source / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "1.2.3"\n')
    return source


def _fake_project_wheel(task, scratch, tree="candidate"):
    """Fixture PEP 517 result for workflow tests without a live build backend."""
    import zipfile
    value = json.loads((task / "project.json").read_text())
    adapter = value["adapter"]
    source = task / tree
    output = scratch / "fake-project-build"
    output.mkdir(parents=True, exist_ok=True)
    dist = adapter["distribution"]["name"].replace("-", "_")
    version = adapter["distribution"]["version"]
    wheel = output / f"{dist}-{version}-py3-none-any.whl"
    entries = {}
    if adapter.get("package"):
        package_root = source / adapter["import_root"] / adapter["package"]
        for path in package_root.rglob("*"):
            if path.is_file() and not path.is_symlink():
                entries[path.relative_to(package_root.parent).as_posix()] = path.read_bytes()
    else:
        path = source / adapter["module_file"]
        entries[Path(adapter["module_file"]).name] = path.read_bytes()
    metadata_root = f"{dist}-{version}.dist-info"
    entries[f"{metadata_root}/METADATA"] = (
        f"Metadata-Version: 2.1\nName: {adapter['distribution']['name']}\n"
        f"Version: {version}\n").encode()
    entries[f"{metadata_root}/WHEEL"] = b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    entries[f"{metadata_root}/RECORD"] = _wheel_record(entries, f"{metadata_root}/RECORD")
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return wheel


def _wheel_record(entries, record_name):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    for name, content in entries.items():
        digest = "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode().rstrip("=")
        writer.writerow((name, digest, str(len(content))))
    writer.writerow((record_name, "", ""))
    return stream.getvalue().encode()


def test_prepare_pins_source_and_guide(tmp_path):
    spec = prepare_project(str(project_source(tmp_path)), root=tmp_path / "controller")
    restored = load_project(spec.id, root=tmp_path / "controller")
    assert restored.source_hash == spec.source_hash
    assert restored.package == "demo"
    assert restored.tests == ["tests/test_value.py"]
    assert (Path(spec.root) / "candidate/demo/__init__.py").read_text() == "def value(x):\n    return x + 1\n"
    assert spec.adapter["layout"] == "flat-package"
    assert spec.configuration_hash
    assert spec.contract["contract_version"] == 3
    assert spec.contract["project_build"]["adapter_id"] == "pep517-wheel-v1"


def test_load_project_rebases_a_relocated_absolute_root(tmp_path):
    controller = tmp_path / "controller"
    spec = prepare_project(str(project_source(tmp_path)), root=controller)
    metadata_path = Path(spec.root) / "project.json"
    metadata = json.loads(metadata_path.read_text())
    metadata["root"] = "/Users/previous-host/portLab/runs/projects/" + spec.id
    metadata_path.write_text(json.dumps(metadata))

    restored = load_project(spec.id, root=controller)

    assert Path(restored.root) == Path(spec.root).resolve()
    assert restored.source_hash == spec.source_hash


def test_configure_project_freezes_and_hashes_replacement_workloads(tmp_path):
    first = {"schema_version": 1, "workloads": [{"id": "one", "module": "demo",
        "function": "value", "role": "primary", "args": [1], "kwargs": {}}]}
    second = {"schema_version": 1, "workloads": [{"id": "two", "module": "demo",
        "function": "value", "role": "primary", "args": [2], "kwargs": {}}]}
    first_path, second_path = tmp_path / "first.json", tmp_path / "second.json"
    first_path.write_text(json.dumps(first))
    second_path.write_text(json.dumps(second))
    controller = tmp_path / "controller"
    spec = prepare_project(str(project_source(tmp_path)), root=controller, workload=first_path)
    old_hash = spec.configuration_hash
    old_workload = Path(spec.root) / spec.workload

    updated = configure_project(spec.id, root=controller, workload=second_path)
    restored = load_project(spec.id, root=controller)

    assert updated.configuration_hash != old_hash
    assert restored.workload_hash == workload_hash(second)
    assert json.loads(old_workload.read_text()) == validate_workloads(first)
    assert json.loads((Path(restored.root) / restored.workload).read_text()) == validate_workloads(second)
    assert (Path(restored.root) / "runs/controller/configurations" / f"{old_hash}.json").is_file()
    current = Path(restored.root) / restored.workload
    current.write_text(json.dumps(first))
    with pytest.raises(ValueError, match="workload changed"):
        load_project(spec.id, root=controller)


def test_workload_only_configuration_preserves_locked_environment(tmp_path):
    workload = {"schema_version": 1, "workloads": [{"id": "one", "module": "demo",
        "function": "value", "role": "primary", "args": [1], "kwargs": {}}]}
    workload_path = tmp_path / "workload.json"
    workload_path.write_text(json.dumps(workload))
    controller = tmp_path / "controller"
    spec = prepare_project(str(project_source(tmp_path)), root=controller)
    contract = json.loads(json.dumps(spec.contract))
    # Simulate metadata completed by the sandboxed PEP 517 hook and recorded
    # in the existing lock, but omitted by static rediscovery on reconfigure.
    contract["distribution"]["requires_python"] = ">=3.8"
    lock = {"schema_version": 1, "metadata": {"name": spec.name,
        "version": spec.version, "requires_python": ">=3.8"}, "artifacts": []}
    locked = ProjectSpec(**{**spec.__dict__, "contract": contract,
        "environment_lock": lock,
        "configuration_hash": _configuration_hash(contract, lock, spec.adapter)})
    _publish_configuration(spec, locked)

    updated = configure_project(spec.id, root=controller, workload=workload_path)

    assert updated.environment_lock == lock
    assert updated.workload_hash == workload_hash(workload)
    assert updated.configuration_hash == _configuration_hash(
        updated.contract, lock, updated.adapter, updated.workload_hash)


def test_configure_project_refreshes_a_revised_guide_hash(tmp_path):
    controller = tmp_path / "controller"
    spec = prepare_project(str(project_source(tmp_path)), root=controller)
    guide = Path(spec.root) / spec.guide
    guide.write_text(guide.read_text() + "\nReviewed scope update.\n")

    with pytest.raises(ValueError, match="guide changed"):
        load_project(spec.id, root=controller)

    updated = configure_project(spec.id, root=controller)
    restored = load_project(spec.id, root=controller)
    assert updated.guide_hash == hashlib.sha256(guide.read_bytes()).hexdigest()
    assert restored.guide_hash == updated.guide_hash


def test_project_test_requirements_use_a_private_installer_and_keep_secrets_out(tmp_path, monkeypatch):
    reference = tmp_path / "reference"
    (reference / "tests").mkdir(parents=True)
    requirements = reference / "tests/requirements.txt"
    requirements.write_text("pypng~=0.0.20\n")
    profiler = ProjectProfiler.__new__(ProjectProfiler)
    profiler.root = tmp_path
    profiler.spec = SimpleNamespace(reference="reference")
    profiler.scratch = tmp_path / "scratch"
    profiler.dependencies = profiler.scratch / "deps"
    profiler.timeout = 15
    profiler.dependency_report = None
    monkeypatch.setattr("harness.project_build._installer_python",
                        lambda location, python: Path("/mock/private-python"))
    observed = {}

    def install(argv, **kwargs):
        observed.update(argv=argv, env=kwargs["env"], cwd=kwargs["cwd"])
        report = Path(argv[argv.index("--report") + 1])
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(json.dumps({"install": [{"metadata": {"name": "pypng",
                                                                  "version": "0.20220715.0"}}]}))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("harness.project_analysis.subprocess.run", install)
    monkeypatch.setenv("DIGITALOCEAN_TOKEN", "canary-do-secret")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "canary-model-secret")
    result = profiler._install_test_dependencies()
    assert result["resolved"] == [("pypng", "0.20220715.0")]
    assert "--only-binary=:all:" in observed["argv"]
    assert "--constraint" not in observed["argv"]
    assert "DIGITALOCEAN_TOKEN" not in observed["env"]
    assert "DEEPSEEK_API_KEY" not in observed["env"]
    assert "canary-do-secret" not in json.dumps(result)
    assert "canary-model-secret" not in json.dumps(result)


def test_profile_keeps_correctness_separate_from_profiler_timing_failures(tmp_path, monkeypatch):
    profiler = ProjectProfiler.__new__(ProjectProfiler)
    profiler.root = tmp_path
    profiler.spec = SimpleNamespace(contract={"contract_version": 3},
                                    environment_lock={"sha256": "locked"})
    profiler.sandbox = object()
    profiler.dependency_report = None
    wheel = tmp_path / "reference.whl"
    wheel.write_bytes(b"wheel-bytes")
    profiler.scratch = tmp_path / "scratch"
    profiler.python = tmp_path / "python"
    profiler.timeout = 37
    monkeypatch.setattr("harness.project_build.build_source_wheel", lambda *args, **kwargs: wheel)
    monkeypatch.setattr("harness.project_build.locked_wheels", lambda *args, **kwargs: [])
    monkeypatch.setattr("harness.project_package.install_public_wheel",
                        lambda *args, **kwargs: {"site": str(tmp_path / "bench"), "site_sha256": "abc",
                                                 "python": "python", "installer": "uv-0.9.5", "native_files": []})
    calls = []

    def run_tests(*args, profile=False, **kwargs):
        calls.append(kwargs.get("modes"))
        assert kwargs.get("timeout") == 37
        return {"passed": True, "pytest_exit": 0, "count": 10, "executed": 10,
                "output": "10 passed",
                "hotspots": [{"path": "demo.py", "function": "value", "line": 1}],
                "allocation_sites": [],
                "modes": {"none": {"passed": True, "pytest_exit": 0, "returncode": 0, "count": 10,
                                   "executed": 10, "output": "10 passed"},
                          "cprofile": {"passed": False, "pytest_exit": 1, "returncode": 1,
                                       "output": "profile overhead exceeded timing assertion"},
                          "tracemalloc": {"passed": True, "returncode": 0}}}

    monkeypatch.setattr("harness.project_tests.run_project_tests", run_tests)
    report = profiler._run("reference")

    assert calls == [("none", "cprofile", "tracemalloc")]
    assert report["passed"] is True
    assert report["pytest_exit"] == 0
    assert report["profiled_test_run_passed"] is False
    assert report["profiled_test_run_exit"] == 1
    assert report["hotspots"][0]["function"] == "value"


def test_profile_without_evidence_fields_returns_a_blocker(tmp_path, monkeypatch):
    profiler = ProjectProfiler.__new__(ProjectProfiler)
    profiler.root = tmp_path
    profiler.spec = SimpleNamespace(contract={"contract_version": 3},
                                    environment_lock={"sha256": "locked"})
    profiler.sandbox = object()
    profiler.dependency_report = None
    wheel = tmp_path / "reference.whl"
    wheel.write_bytes(b"wheel-bytes")
    profiler.scratch = tmp_path / "scratch"
    profiler.python = tmp_path / "python"
    profiler.timeout = 15
    monkeypatch.setattr("harness.project_build.build_source_wheel", lambda *args, **kwargs: wheel)
    monkeypatch.setattr("harness.project_build.locked_wheels", lambda *args, **kwargs: [])
    monkeypatch.setattr("harness.project_package.install_public_wheel",
                        lambda *args, **kwargs: {"site": str(tmp_path / "bench"), "site_sha256": "abc",
                                                 "python": "python", "installer": "uv-0.9.5", "native_files": []})

    def run_tests(*args, profile=False, **kwargs):
        return {"passed": True, "pytest_exit": 0, "count": 10, "executed": 10,
                "output": "10 passed", "hotspots": [], "allocation_sites": [],
                "modes": {"none": {"passed": True, "pytest_exit": 0, "returncode": 0,
                                   "count": 10, "executed": 10, "output": "10 passed"},
                          "cprofile": {"passed": False, "pytest_exit": 1, "returncode": 1,
                                       "count": 2, "executed": 2, "output": "2 failed"}}}

    monkeypatch.setattr("harness.project_tests.run_project_tests", run_tests)
    report = profiler._run("reference")

    assert report["passed"] is False
    assert report["blocker"]["code"] == "profile-evidence-empty"
    assert report["hotspots"] == []
    assert report["allocation_sites"] == []
    assert report["profiled_test_run_passed"] is False
    assert report["profiled_test_run_exit"] == 1
    assert "2 failed" in report["profiled_test_run_output"]


def test_project_test_requirements_reject_install_directives(tmp_path, monkeypatch):
    reference = tmp_path / "reference"
    (reference / "tests").mkdir(parents=True)
    (reference / "tests/requirements.txt").write_text("-e git+https://example.test/pkg\n")
    profiler = ProjectProfiler.__new__(ProjectProfiler)
    profiler.root = tmp_path
    profiler.spec = SimpleNamespace(reference="reference")
    profiler.scratch = tmp_path / "scratch"
    profiler.dependencies = profiler.scratch / "deps"
    profiler.timeout = 15
    with pytest.raises(ValueError, match="unsupported test dependency entry"):
        profiler._install_test_dependencies()


def test_baseline_project_requires_an_explicit_dependency_lock(tmp_path):
    spec = prepare_project(str(project_source(tmp_path)), root=tmp_path / "controller")
    result = baseline_project(spec, load_config())
    assert not result["result"]["passed"]
    assert "resolve-dependencies" in result["result"]["blocker"]["reason"]


def test_project_build_uses_only_hashed_locked_wheels(tmp_path):
    root = tmp_path / "project"
    artifacts = root / "runs/controller/project-artifacts"
    artifacts.mkdir(parents=True)
    locked = artifacts / "pytest-8.0-py3-none-any.whl"
    locked.write_bytes(b"locked wheel")
    (artifacts / "unlocked-99-py3-none-any.whl").write_bytes(b"extra wheel")
    metadata = {"contract": {"contract_version": 2}, "environment_lock": {"artifacts": [
        {"filename": locked.name, "sha256": hashlib.sha256(locked.read_bytes()).hexdigest()}]}}
    (root / "project.json").write_text(json.dumps(metadata))
    assert locked_wheels(root, artifacts) == [locked]
    locked.write_bytes(b"tampered wheel")
    with pytest.raises(BuildBlocker, match="missing or changed"):
        locked_wheels(root, artifacts)


def test_cli_lists_generic_baseline_command():
    from harness.cli import parser
    args = parser().parse_args(["baseline-project", "sample-1234567890"])
    assert args.command == "baseline-project"


@pytest.mark.parametrize("layout,relative", [
    ("flat", "demo/__init__.py"), ("src", "src/demo/__init__.py"),
    ("module", "demo.py"),
])
def test_adapter_infers_supported_layouts(tmp_path, layout, relative):
    source = tmp_path / layout
    target = source / relative
    target.parent.mkdir(parents=True)
    target.write_text("def value(x):\n    return x + 1\n")
    tests = source / "tests"
    tests.mkdir()
    (tests / "test_value.py").write_text("def test_value(): pass\n")
    spec = prepare_project(str(source), root=tmp_path / f"controller-{layout}")
    assert spec.adapter["layout"] == {"flat": "flat-package", "src": "src-package",
                                       "module": "single-module"}[layout]
    assert load_project(spec.id, root=tmp_path / f"controller-{layout}").configuration_hash == spec.configuration_hash


@pytest.mark.parametrize("layout", ["flat-package", "src-package", "single-module"])
def test_supported_layouts_build_and_import_isolated_wheels_offline(tmp_path, layout, monkeypatch):
    source = tmp_path / layout
    package_root = source / ("src" if layout == "src-package" else "")
    if layout == "single-module":
        (package_root).mkdir(parents=True)
        (package_root / "demo.py").write_text("def value(x): return x + 1\n")
    else:
        package = package_root / "demo"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("def value(x): return x + 1\n")
        (package / "payload.json").write_text('{"layout": "' + layout + '"}\n')
    tests = source / "tests"
    tests.mkdir(parents=True)
    (tests / "test_value.py").write_text("def test_value(): pass\n")
    (source / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "1.0.0"\n')
    spec = prepare_project(str(source), root=tmp_path / "controller")
    approve_project_guide(spec.id, "fixture reviewer", tmp_path / "controller")
    task, _ = _prepare_writer_task(spec, "wheel-" + layout)
    scratch = task / "runs/sandbox/layout-wheel"
    sandbox = sandbox_for(task, [task / "candidate", ROOT / ".toolchain", ROOT / ".venv"], [], scratch)
    sandbox.preflight()
    monkeypatch.setattr(workflow_checks, "locked_wheels", lambda *args, **kwargs: [])
    monkeypatch.setattr(workflow_checks, "build_source_wheel",
                        lambda task, contract, artifacts, sandbox, **kwargs:
                            _fake_project_wheel(task, sandbox.scratch, "candidate"))
    monkeypatch.setattr(workflow_checks, "run_project_tests",
                        lambda task, contract, wheel, artifacts, sandbox, tree, **kwargs: {
                            "passed": True, "returncode": 0, "output": "fixture tests passed",
                            "timed_out": False, "runner": contract["tests"]["runner"],
                            "tests": contract["tests"]["files"], "installer": "pip-24.2"})
    checks = ProjectChecks(task, sandbox, ["candidate/tests/test_value.py"], 300, 20_000)
    try:
        wheel = checks.run("wheel")
        assert wheel["returncode"] == 0, wheel["output"]
        assert wheel["installation"]["import_check"]["returncode"] == 0
        site = checks.installed_site
        public_path = site / ("demo.py" if layout == "single-module" else "demo/__init__.py")
        assert public_path.is_file()
        assert str(site.resolve()) in wheel["installation"]["import_check"]["module_file"]
        if layout != "single-module":
            assert (site / "demo/payload.json").read_text() == '{"layout": "' + layout + '"}\n'
    finally:
        # Cargo build outputs are disposable and otherwise accumulate because
        # pytest retains each parametrized tmp_path for the entire session.
        for build_cache in scratch.rglob("*"):
            if (build_cache.name in {"target", "wheel-target"} and build_cache.is_dir()
                    and not build_cache.is_symlink()):
                shutil.rmtree(build_cache, ignore_errors=True)


@pytest.mark.parametrize("layout,regression_repair", [
    pytest.param("flat-package", False, id="flat-package"),
    pytest.param("src-package", False, id="src-package"),
    pytest.param("single-module", False, id="single-module"),
    pytest.param("flat-package", True, id="regression-repair")])
def test_fake_client_project_workflow_accepts_each_supported_layout(tmp_path, layout, regression_repair, monkeypatch):
    source = tmp_path / "source"
    source_root = source / ("src" if layout == "src-package" else "")
    if layout == "single-module":
        source_root.mkdir(parents=True)
        source_file = source_root / "demo.py"
    else:
        source_file = source_root / "demo/__init__.py"
        source_file.parent.mkdir(parents=True)
    source_file.write_text('''def value(n):
    if n < 0:
        raise ValueError("negative")
    if n == 0:
        return 0
    total = 0
    for i in range(n):
        total += (i * 31) % 17
    return total
''')
    tests = source / "tests"
    tests.mkdir(parents=True)
    (tests / "test_value.py").write_text('''import pytest
from demo import value

def test_positive():
    assert value(2) == 14

def test_fallback():
    assert value(0) == 0

def test_invalid():
    with pytest.raises(ValueError, match="negative"):
        value(-1)
''')
    (source / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "1.0.0"\n')
    controller = tmp_path / "controller"
    spec = prepare_project(str(source), root=controller)
    from dataclasses import replace
    from harness.project_build import _digest
    from harness.projects import _configuration_hash
    lock = {"schema_version": 2, "build": {"artifacts": []}, "execution": {"artifacts": []},
            "python": platform.python_version(), "platform": sysconfig.get_platform()}
    lock["sha256"] = _digest(lock)
    spec = replace(spec, environment_lock=lock,
                   configuration_hash=_configuration_hash(spec.contract, lock, spec.adapter))
    (Path(spec.root) / "project.json").write_text(json.dumps(spec.metadata()))
    monkeypatch.setattr(workflow_checks, "locked_wheels", lambda *args, **kwargs: [])
    monkeypatch.setattr(workflow_checks, "build_source_wheel",
                        lambda task, contract, artifacts, sandbox, **kwargs:
                            _fake_project_wheel(task, sandbox.scratch, "candidate"))
    monkeypatch.setattr(workflow_checks, "run_project_tests",
                        lambda task, contract, wheel, artifacts, sandbox, tree, **kwargs: {
                            "passed": True, "returncode": 0, "output": "fixture tests passed",
                            "timed_out": False, "runner": contract["tests"]["runner"],
                            "tests": contract["tests"]["files"], "installer": "pip-24.2"})
    def fake_reference_baseline(spec, config):
        import zipfile
        project_root = Path(spec.root)
        scratch = project_root / "runs/sandbox/project-baseline"
        wheel_dir = scratch / "reference-project-wheel"
        wheel = _fake_project_wheel(project_root, scratch, "reference")
        site = scratch / "reference-installed-site"
        from harness.sandbox import sandbox_for
        sandbox = sandbox_for(project_root, [project_root / "reference", ROOT / ".venv", ROOT / "harness"], [], scratch)
        sandbox.preflight()
        installation = workflow_package.install_public_wheel(wheel, site, python=ROOT / ".venv/bin/python", sandbox=sandbox)
        result = {"passed": True, "reference_wheel": {"path": str(wheel),
            "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(), "installation": installation}}
        payload = {"project_id": spec.id, "source_hash": spec.source_hash,
            "configuration_hash": spec.configuration_hash, "environment_lock_hash": spec.environment_lock["sha256"],
            "result": result}
        (project_root / "runs/bundle/project-baseline.json").write_text(json.dumps(payload))
        return payload
    monkeypatch.setattr(workflow_checks, "baseline_project", fake_reference_baseline)
    def fake_execute_workloads(spec, manifest, tree="reference", *, samples=9,
                               package_root_override=None, profile=False, timing_mode="final",
                               minimum_batch_seconds=None):
        rows = []
        extension_symbol = spec.adapter["extension_import_name"] + ".compute"
        source_path = (spec.adapter.get("module_file") or
            (Path(spec.import_root) / spec.package / "__init__.py").as_posix())
        for item in manifest["workloads"]:
            timing_batches = {"smoke": 1, "search": 3, "final": 9}[timing_mode]
            candidate_native_calls = (timing_batches * item.get("native_calls_per_call", 1)
                                      if tree == "candidate" and item.get("native_required") else 0)
            sample_ns = (50_000_000 if tree == "candidate" and item["role"] == "primary"
                         else 100_000_000)
            value = item.get("args", [0])[0] if item.get("args") else 0
            if value < 0:
                    output = {"status": "exception", "class": "builtins.ValueError",
                              "message": "negative",
                              "args": {"type": "builtins.tuple", "value": [
                                  {"type": "builtins.str", "value": "negative"}]},
                              "attributes": {}}
            else:
                total = sum((index * 31) % 17 for index in range(value))
                output = {"status": "return", "value": {"type": "builtins.int", "value": total}}
            measured_profile = {"profiled_wall_seconds": .1,
                "unprofiled_wall_median_seconds": .1, "profile_overhead_ratio": 1.0,
                "hotspots": [{"path": source_path, "source_path": source_path,
                    "line": 1, "function": "value", "calls": 1,
                    "self_seconds": .03, "cumulative_seconds": .03}]}
            rows.append({"id": item["id"], "role": item["role"],
                "result": output,
                "samples_ns": [sample_ns] * samples, "peak_rss_bytes": 1000,
                "peak_rss_samples": [1000] * samples,
                    "timing_target_met": True,
                    "timing_calibration_seconds": MIN_TIMING_CALIBRATION_SECONDS,
                    "timing_batch_size": 1,
                "native_timed_calls": [{"delta": candidate_native_calls,
                    "expected": candidate_native_calls,
                    "candidate_expected": timing_batches * item.get("native_calls_per_call", 1),
                    "observed_calls_per_invocation": item.get("native_calls_per_call", 1)
                        if tree == "candidate" and item.get("native_required") else 0,
                    "symbols": {extension_symbol: candidate_native_calls // timing_batches}
                        if candidate_native_calls else {},
                    "timed_invocations": timing_batches,
                    "timing_batch_aligned": True,
                    "candidate_calls_per_invocation": item.get("native_calls_per_call", 1)
                        if item.get("native_required") else 0,
                    "extension_loaded": tree == "candidate"}] * samples,
                **({"profile": measured_profile} if profile else {})})
        if timing_mode == "smoke":
            for row in rows:
                call = row["native_timed_calls"][0]
                route = {"protocol": "dispatch-observation-v1",
                    "candidate_extension_entries": call["delta"], "candidate_extension_symbols": call["symbols"],
                    "upstream_extension_symbols": {}, "possible_upstream_replay": False,
                    "marker_events": [{"event": "native_used", "operation": "value"}] if call["delta"] else [],
                    "result_selection": "native_used" if call["delta"] else "unknown-without-shim-marker"}
                row.update(native_accounting_protocol="cold-warm-v1", route_observations=[route] * samples,
                    smoke_observations=[[{"phase": phase, "result": row["result"],
                        "native_timed_calls": call, "route_observation": route}
                        for phase in ("initial", "warm-1", "warm-2")] for _ in range(samples)])
        return {"results": rows, "workloads": manifest,
                "workload_hash": workload_hash(manifest)}
    monkeypatch.setattr(workflow_checks, "execute_workloads", fake_execute_workloads)
    monkeypatch.setattr(workflow_profiling, "execute_workloads", fake_execute_workloads)
    monkeypatch.setattr(project_workflow, "execute_workloads", fake_execute_workloads)
    paired_calls = {"search": 0}

    def fake_paired_workloads(project_spec, manifest, candidate_site, *, samples,
                              reference_site=None, mode="final", minimum_batch_seconds=None):
        assert minimum_batch_seconds == config["performance"]["sample_seconds"]
        from harness.project_analysis import PROJECT_FINAL_TIMING_BATCHES
        process_pairs = PROJECT_SEARCH_PROCESS_SAMPLES if mode == "search" else PROJECT_PAIRED_PROCESS_SAMPLES
        timing_batches = PROJECT_SEARCH_TIMING_BATCHES if mode == "search" else PROJECT_FINAL_TIMING_BATCHES
        assert samples == process_pairs
        if mode == "search":
            paired_calls["search"] += 1
            improves = paired_calls["search"] <= (2 if regression_repair else 1)
            if regression_repair and paired_calls["search"] == 2:
                assert (Path(project_spec.root) / "candidate/native/src/lib.rs").read_text() == rust
                assert "_native.compute(n)" in (Path(project_spec.root) / candidate_source).read_text()
        else:
            improves = True
        baseline_smoke = fake_execute_workloads(project_spec, manifest, "reference", samples=1,
            package_root_override=reference_site, timing_mode="smoke")
        rows = {"reference": [], "candidate": []}
        for item, smoke_row in zip(manifest["workloads"], baseline_smoke["results"]):
            reference_ns = [100_000_000] * process_pairs
            candidate_ns = [90_000_000 if improves else 100_000_000] * process_pairs
            if regression_repair and mode == "search" and paired_calls["search"] == 1 and item["id"] == "boundary":
                candidate_ns = [200_000_000] * process_pairs
            calls_per_invocation = (item.get("native_calls_per_call", 1)
                                    if item.get("native_required") else 0)
            expected = calls_per_invocation * timing_batches
            for side, timings in (("reference", reference_ns), ("candidate", candidate_ns)):
                observed = calls_per_invocation if side == "candidate" else 0
                extension_symbol = project_spec.adapter["extension_import_name"] + ".compute"
                native = ([{"delta": observed * timing_batches, "expected": observed * timing_batches,
                    "candidate_expected": expected,
                    "observed_calls_per_invocation": observed,
                    "symbols": {extension_symbol: observed} if observed else {},
                    "timed_invocations": timing_batches,
                    "timing_batch_aligned": True,
                    "candidate_calls_per_invocation": calls_per_invocation,
                    "extension_loaded": side == "candidate"} for _ in range(process_pairs)])
                rows[side].append({"id": item["id"], "role": item["role"],
                    "result": smoke_row["result"], "samples_ns": timings,
                    "peak_rss_bytes": 1000, "peak_rss_samples": [1000] * process_pairs,
                    "native_timed_calls": native,
                    "timing_mode": mode,
                    "timing_batches_per_process": timing_batches})
        workloads_value = {"schema_version": 1, "workloads": manifest["workloads"]}
        return tuple({"results": rows[side], "workloads": workloads_value,
                      "workload_hash": workload_hash(workloads_value)}
                     for side in ("reference", "candidate"))

    monkeypatch.setattr(workflow_checks, "execute_paired_workloads", fake_paired_workloads)
    monkeypatch.setattr(project_workflow, "execute_paired_workloads", fake_paired_workloads)
    def fake_project_profile(spec, config):
        source_path = (Path(spec.root) / spec.reference / spec.adapter["module_file"]
                       if spec.adapter.get("module_file") else
                       Path(spec.root) / spec.reference / spec.import_root / spec.package / "__init__.py")
        tree = ast.parse(source_path.read_text())
        function = next(node for node in ast.walk(tree)
                        if isinstance(node, ast.FunctionDef) and node.name == "value")
        reference = {"passed": True, "pytest_exit": 0, "hotspots": [{
            "path": source_path.relative_to(Path(spec.root) / spec.reference).as_posix(),
            "line": function.lineno, "function": "value", "self_seconds": 1.0}],
            "allocation_sites": []}
        compact = workflow_analysis.research_profile(spec, reference)
        report = {"project_id": spec.id, "source_hash": spec.source_hash,
                  "configuration_hash": spec.configuration_hash, "reference": reference,
                  "inventory": {"opportunities": compact["hotspots"],
                      "allocation_sites": compact["allocation_sites"], "stop": compact["stop"],
                      "reason": compact["stop_reason"]},
                  "test_dependencies": None}
        workflow_runtime.dump(workflow_checks._evidence_root(spec) / "reference-profile.json", report)
        workflow_runtime.dump(workflow_checks._evidence_root(spec) / "research-profile.json", compact)
        return {"passed": True, "pytest_exit": 0, "source_hash": spec.source_hash,
                "hotspots": compact["hotspot_count"],
                "allocation_sites": compact["allocation_site_count"], "stop": compact["stop"],
                "reason": compact["stop_reason"], "evidence": "runs/bundle/reference-profile.json"}
    monkeypatch.setattr(workflow_profiling, "profile_project", fake_project_profile)
    approve_project_guide(spec.id, "fixture reviewer", controller)
    config = copy.deepcopy(load_config())
    config["limits"].update(max_turns=300, max_tokens=50_000_000, max_cost_usd=100.0,
                            max_output_tokens=8192, command_timeout=300)
    profile_status = workflow_profiling.profile_project(spec, config)
    assert profile_status["passed"]
    assert profile_status["pytest_exit"] == 0
    assert "tests" not in profile_status
    profile = json.loads((Path(spec.root) / "runs/bundle/research-profile.json").read_text())
    hotspot = next(row for row in profile["hotspots"] if row["function"] == "value")
    module = spec.adapter["module_name"]
    workloads = [
        {"id": "valid", "module": module, "function": "value", "role": "primary",
         "args": [5000], "kwargs": {}, "native_observation_module": module,
         "native_calls_per_call": 1, "native_required": True, "case": "valid"},
        {"id": "boundary", "module": module, "function": "value", "role": "regression",
         "args": [1], "kwargs": {}, "native_observation_module": module,
         "native_calls_per_call": 0, "native_required": False, "case": "boundary"},
        {"id": "invalid", "module": module, "function": "value", "role": "regression",
         "args": [-1], "kwargs": {}, "native_observation_module": module,
         "native_calls_per_call": 0, "native_required": False, "case": "invalid"},
        {"id": "fallback", "module": module, "function": "value", "role": "regression",
         "args": [0], "kwargs": {}, "native_observation_module": module,
         "native_calls_per_call": 0, "native_required": False, "case": "fallback"},
    ]
    workload_document = {"schema_version": 1, "workloads": workloads}
    (Path(spec.root) / "workloads.json").write_text(json.dumps(workload_document))
    selected_workload_hash = workload_hash(workload_document)
    spec = replace(spec, workload="workloads.json", workload_hash=selected_workload_hash,
                   configuration_hash=_configuration_hash(
                       spec.contract, spec.environment_lock, spec.adapter, selected_workload_hash))
    (Path(spec.root) / "project.json").write_text(json.dumps(spec.metadata()))
    Git(Path(spec.root)).checkpoint("workloads.json", "Pin selected workloads")
    ext_leaf = spec.adapter["extension_import_name"].split(".")[-1]
    rust = f'''use pyo3::prelude::*;

#[pyfunction]
fn compute(n: i64) -> i64 {{
    let mut total = 0i64;
    for i in 0..n {{
        total += (i * 31) % 17;
    }}
    total
}}

#[pymodule]
fn {ext_leaf}(_m: &Bound<'_, PyModule>) -> PyResult<()> {{
    _m.add_function(wrap_pyfunction!(compute, _m)?)?;
    Ok(())
}}
'''
    import_text = (f"try:\n    from . import {ext_leaf} as _native\n"
                   "except ImportError:\n    _native = None\n\n") if spec.adapter["package"] else (
                   f"try:\n    import {spec.adapter['extension_import_name']} as _native\n"
                   "except ImportError:\n    _native = None\n\n")
    source_rel = hotspot["path"]
    candidate_source = "candidate/" + source_rel
    done = {"status": "done", "files_changed": [candidate_source, "candidate/native/src/lib.rs"],
            "deviations": [], "blockers": [], "notes": "Fixture worker completed the declared kernel.",
            "implemented_member_ids": [f"{hotspot['path']}::value::{hotspot['line']}"],
            "native_entry_points": ["compute"],
            "native_calls_per_public_call": {"valid": 1, "boundary": 0, "invalid": 0, "fallback": 0}}
    progress = {"decisions": ["port the measured full function"], "completed_work": [],
        "next_actions": ["implement and verify"], "blockers": [],
        "rationale": "keep the loop in one native entry",
        "expected_effect": "remove the repeated Python loop",
        "uncertainty": "input-size behavior is not measured yet",
        "proposed_native_boundary": "compute the complete numeric loop in Rust",
        "native_representation": "Rust-owned scalar result", "measured_entry_points": ["demo.value"],
        "connected_helpers": ["compute"], "boundary_member_ids": [f"{hotspot['path']}::value::{hotspot['line']}"],
        "expected_crossing_counts": {"valid": 1}, "call_counts": {"valid": 1},
        "argument_shapes": "one positive integer",
        "crossing_costs": "one function crossing per call; conversion, retained Python, and callback costs included"}
    approve = {"verdict": "approve", "issues": []}
    def profile_selected_workloads(project_spec, project_config, manifest):
        return fake_execute_workloads(project_spec, manifest, "reference", samples=9, profile=True)

    def profile_discovery_workloads(project_spec, project_config):
        from harness.project_workloads import derive_discovery_workloads
        from harness.source_identity import python_identity
        discovered = derive_discovery_workloads(project_spec)
        evidence_root = workflow_checks._evidence_root(project_spec)
        manifest_path = evidence_root / "discovery-workloads.json"
        manifest_path.write_text(json.dumps(discovered["manifest"]))
        profiled = fake_execute_workloads(project_spec, discovered["manifest"], "reference",
                                          samples=5, profile=True)
        source_path = (project_spec.adapter.get("module_file") or
            (Path(project_spec.import_root) / project_spec.package / "__init__.py").as_posix())
        provenance = {row["id"]: row for row in discovered["provenance"]}
        rows = []
        for row in profiled["results"]:
            row["discovery_profile"] = {"complete": True, "edges": [], "calls": {},
                "arguments": {}, "returns": {}, "seed": 731,
                "py_spy": {"complete": True, "repetitions": [{"complete": True,
                    "sample_count": 1000, "python_samples": 1000, "native_samples": 0,
                    "python_function_samples": {f"{source_path}::value:2": 1000}}] * 5}}
            row["weight"] = provenance[row["id"]]["importance_weight"]
            row["source"] = provenance[row["id"]]["source"]
            row["source_kind"] = provenance[row["id"]]["source_kind"]
            rows.append(row)
        evidence = {"schema": "discovery-evidence-v1", "complete": True,
            "fingerprint": "fixture-discovery-evidence", "python": python_identity(),
            "workload_hash": profiled["workload_hash"], "results": rows,
            "workloads": discovered["manifest"]["workloads"]}
        (evidence_root / "discovery-profile.json").write_text(json.dumps(evidence))
        return evidence

    monkeypatch.setattr(workflow_profiling, "_profile_discovery_workloads", profile_discovery_workloads)
    import harness.discovery_calibration
    monkeypatch.setattr(harness.discovery_calibration, "calibrate", lambda _evidence: {
        "complete": True, "fingerprint": "fixture-calibration", "image_fingerprint": "fixture-image",
        "costs": {"ffi_seconds": 1e-7, "conversion_seconds": {"default": 0.0}}})

    monkeypatch.setattr(workflow_profiling, "_profile_reference_workloads", profile_selected_workloads)
    client = FakeClient([
        fake_response(("progress", "save_progress", progress),
            ("rust", "write_file", {"path": "candidate/native/src/lib.rs", "content": rust}),
            ("import", "patch_file", {"path": candidate_source, "old_text": "def value(n):",
                "new_text": import_text + "def value(n):"}),
            ("dispatch", "patch_file", {"path": candidate_source, "old_text": "    total = 0",
                "new_text": "    if _native is not None and n > 1:\n        return _native.compute(n)\n    total = 0"}),
            ("check", "run_cmd", {"command_id": "check"}),
            ("clippy", "run_cmd", {"command_id": "clippy"}),
            ("wheel", "run_cmd", {"command_id": "wheel"}),
            ("tests", "run_cmd", {"command_id": "mapped_tests"})),
        fake_response(("checkpoint-rust", "commit_file", {"path": "candidate/native/src/lib.rs", "message": "Port fixture kernel"}),
                      ("checkpoint-python", "commit_file", {"path": candidate_source, "message": "Wire fixture kernel"}),
                      ("done", "submit_result", done)),
        *([fake_response(("repair-progress", "save_progress", progress),
            ("repair-dispatch", "patch_file", {"path": candidate_source,
                "old_text": "if _native is not None and n > 1:",
                "new_text": "if n > 1 and _native is not None:"}),
            ("repair-check", "run_cmd", {"command_id": "check"}),
            ("repair-clippy", "run_cmd", {"command_id": "clippy"}),
            ("repair-wheel", "run_cmd", {"command_id": "wheel"}),
            ("repair-tests", "run_cmd", {"command_id": "mapped_tests"})),
           fake_response(("repair-checkpoint", "commit_file", {"path": candidate_source,
                "message": "Guard the short-input path before native lookup"}),
            ("repair-done", "submit_result", done))] if regression_repair else []),
        fake_response(("implementation-review", "submit_review", approve)),
    ])
    store = Store(tmp_path / "state")
    try:
        run_id = create_project_run(spec, store)
        result = asyncio.run(execute_project_run(spec, run_id, client, store, config))
        assert result["state"] == "accepted", result
        baseline = json.loads((Path(spec.root) / "runs/bundle/workload-baseline.json").read_text())
        assert baseline["smoke_evidence"]["results"][0]["native_accounting_protocol"] == "cold-warm-v1"
        assert len(result["optimization"]["search_rounds"]) == (2 if regression_repair else 1)
        assert [row["gain"] for row in result["optimization"]["search_rounds"]] == ([False, True] if regression_repair else [True])
        assert paired_calls["search"] == (2 if regression_repair else 1)
        assert result["performance"]["passed"]
        assert result["speedup_summary"] == result["performance"]["speedup_summary"]
        # The overall estimate is the primary timed mix; regression cases remain
        # covered by correctness and per-workload slowdown gates, not its aggregate.
        assert result["speedup_summary"]["overall"]["workload_ids"] == ["valid"]
        targets = result["speedup_summary"]["targeted_workloads"]
        assert [row["id"] for row in targets] == ["valid"]
        assert targets[0]["speedup"] == next(row["speedup"] for row in
            result["performance"]["comparison"]["cases"] if row["id"] == "valid")
        assert result["performance"]["native_calls_verified"]
        wheel = result["verification"]["wheel"]
        assert result["performance"]["candidate_wheel_sha256"] == wheel["final_wheel_sha256"]
        assert hashlib.sha256(Path(wheel["final_wheel"]).read_bytes()).hexdigest() == wheel["final_wheel_sha256"]
        assert result["review"]["verdict"] == "approve"
        assert result["accepted_commit"]
        assert len(client.requests) == (5 if regression_repair else 3)
        if regression_repair:
            repair_prompt = json.loads(client.requests[2]["messages"][0]["content"])
            assert repair_prompt["contract"] == "portlab-writer-v3"
            assert repair_prompt["prompt_kind"] == "repair"
            assert repair_prompt["extension_name"] == spec.adapter["extension_import_name"]
            assert repair_prompt["mapped_tests"]
            assert "prior_search_round" not in repair_prompt
            assert "boundary_summary" in repair_prompt
        review_content = client.requests[-1]["messages"][0]["content"]
        if review_content.startswith("Read the complete task prompt at "):
            relative = review_content.split(" at ", 1)[1].split(" (sha256 ", 1)[0]
            review_content = next(Path(spec.root).glob(f".tasks/**/{relative}")).read_text()
        review_prompt = json.loads(review_content)
        assert any("def value(n):" in source for source in review_prompt["pristine_reference_sources"].values())
        assert "Compare the final diff with pristine source" in review_prompt["review_instructions"]
        review_sessions = [event["payload"]["session"] for event in store.events(run_id)
                           if event["kind"] == "agent_end" and
                           event["payload"].get("session", "").startswith("project-implementation-review-")]
        assert len(review_sessions) == 1
        assert review_sessions[0] != "project-implementation-review-0"
    finally:
        store.close()
        # Cargo's target directory is a disposable cache. pytest retains each
        # tmp_path until a later session, so leaving compiled worker artifacts
        # here makes the full integration suite exhaust constrained temp disks.
        tasks = Path(spec.root) / ".tasks"
        if tasks.is_dir() and not tasks.is_symlink():
            for target in tasks.rglob("*"):
                if (target.name in {"target", "wheel-target"} and target.is_dir()
                        and not target.is_symlink()):
                    shutil.rmtree(target, ignore_errors=True)


def test_configuration_upgrade_invalidates_old_approval(tmp_path, monkeypatch):
    source = project_source(tmp_path)
    controller = tmp_path / "controller"
    spec = prepare_project(str(source), root=controller)
    metadata = Path(spec.root) / "project.json"
    value = json.loads(metadata.read_text())
    value.pop("adapter")
    value.pop("configuration_hash")
    metadata.write_text(json.dumps(value))
    from harness.projects import approve_project_guide
    approve_project_guide(spec.id, "reviewer", controller)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-test")
    upgraded = configure_project(spec.id, root=controller)
    assert upgraded.configuration_hash
    with pytest.raises(ValueError, match="review this project's exact"):
        live_preflight_project(spec.id, controller)


def test_project_acceptance_squashes_only_approved_outputs_and_is_idempotent(tmp_path):
    source = project_source(tmp_path)
    controller = tmp_path / "controller"
    spec = prepare_project(str(source), root=controller)
    approve_project_guide(spec.id, "reviewer", controller)
    task, _ = _prepare_writer_task(spec, "acceptance-fixture")
    source_output = "candidate/demo/__init__.py"
    (task / source_output).write_text("def value(x): return x + 2\n")
    task_git = Git(task)
    task_git.checkpoint(source_output, "Change the fixture function")
    record = json.loads((task / "runs/controller/project-task.json").read_text())
    paths = [source_output, "candidate/native/Cargo.toml", "candidate/native/Cargo.lock",
             "candidate/native/src/lib.rs"]
    integration = Git(Path(spec.root))
    accepted = integration.accept_project(task_git, record["parent_base"],
                                           "acceptance-fixture", paths)
    assert (Path(spec.root) / source_output).read_text() == "def value(x): return x + 2\n"
    assert (Path(spec.root) / "candidate/native/Cargo.toml").is_file()
    assert integration.head() == accepted
    assert integration.accept_project(task_git, record["parent_base"],
                                      "acceptance-fixture", paths) == accepted


def test_adapter_configuration_tampering_is_detected(tmp_path):
    spec = prepare_project(str(project_source(tmp_path)), root=tmp_path / "controller")
    path = Path(spec.root) / "project.json"
    value = json.loads(path.read_text())
    value["adapter"]["package"] = "../escape"
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError):
        load_project(spec.id, root=tmp_path / "controller")


def test_adapter_rejects_executable_configuration(tmp_path):
    from harness.project_adapter import validate_adapter
    source = project_source(tmp_path)
    spec = prepare_project(str(source), root=tmp_path / "controller")
    raw = dict(spec.adapter, commands={"build": "sh -c unsafe"})
    with pytest.raises(ValueError, match="unsupported or executable"):
        validate_adapter(raw, Path(spec.root) / "reference", spec.name, spec.version)


def test_contract_infers_common_project_backend_and_test_requirements(tmp_path):
    source = tmp_path / "demo"
    package = source / "src/demo"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("def value(): return 1\n")
    (source / "tests").mkdir()
    (source / "tests/test_demo.py").write_text("def test_value(): pass\n")
    (source / "pyproject.toml").write_text(
        '[build-system]\nrequires=["setuptools>=68"]\nbuild-backend="setuptools.build_meta"\n'
        '[project]\nname="demo-distribution"\nversion="1.0"\ndependencies=["attrs>=20"]\n'
        '[project.optional-dependencies]\ntest=["pytest>=8"]\n')
    adapter = infer_adapter(source, "demo-distribution", "1.0")
    contract = project_contract(source, "demo-distribution", "1.0", adapter)
    assert contract["project_build"]["backend"] == "setuptools.build_meta"
    assert contract["project_build"]["requires"] == ["setuptools>=68"]
    assert contract["imports"]["modules"] == ["demo_distribution"] or contract["imports"]["modules"] == ["demo"]
    assert contract["dependencies"]["runtime"] == ["attrs>=20"]
    assert "pytest>=8" in contract["dependencies"]["test"]
    assert contract["tests"]["runner"] == "pytest"


def test_contract_records_tox_profile_and_requires_nox_selection(tmp_path):
    source = project_source(tmp_path)
    (source / "tox.ini").write_text("[testenv]\ncommands =\n    python -m pytest -q\n")
    adapter = infer_adapter(source, "demo", "1.2.3")
    contract = project_contract(source, "demo", "1.2.3", adapter)
    assert contract["tests"]["runner"] == "pytest"
    assert contract["tests"]["profile"] == "tox:testenv"
    (source / "noxfile.py").write_text("def sessions(session): pass\n")
    contract = project_contract(source, "demo", "1.2.3", adapter)
    assert contract["tests"]["runner"] is None
    assert contract["tests"]["profile"] == "nox:select-session"


def test_configure_project_selects_one_test_dependency_profile(tmp_path):
    source = project_source(tmp_path)
    (source / "pyproject.toml").write_text(
        '[project]\nname="demo"\nversion="1.2.3"\n'
        '[project.optional-dependencies]\ntest=["pytest>=8"]\ndev=["hypothesis>=6"]\n')
    controller = tmp_path / "controller"
    spec = prepare_project(str(source), root=controller)
    assert spec.contract["dependencies"]["selection_required"]
    override = tmp_path / "project.json"
    override.write_text(json.dumps({"adapter": spec.adapter, "contract": {
        "dependencies": {"selected_test_profile": "optional-dependencies:dev"}}}))
    configured = configure_project(spec.id, override, controller)
    assert not configured.contract["dependencies"]["selection_required"]
    assert configured.contract["dependencies"]["selected_test_profile"] == "optional-dependencies:dev"
    assert "hypothesis>=6" in configured.contract["dependencies"]["test"]


@pytest.mark.parametrize("layout,with_init", [("namespace-package", False), ("flat-package", True)])
def test_adapter_supports_namespace_package_layout(tmp_path, layout, with_init):
    source = tmp_path / layout
    package = source / "demo"
    package.mkdir(parents=True)
    if with_init:
        (package / "__init__.py").write_text("value = 1\n")
    else:
        (package / "value.py").write_text("value = 1\n")
    raw = {"adapter_id": "pyo3-maturin-v1", "adapter_version": 1,
           "layout": layout, "import_root": ".", "package": "demo",
           "test_roots": []}
    result = validate_adapter(raw, source, "demo-dist", "1.0")
    assert result.layout == layout
    assert result.modules == ("demo",)


def test_multi_package_inference_records_secondary_imports(tmp_path):
    source = tmp_path / "multi"
    for package in ("demo", "demo_helpers"):
        directory = source / package
        directory.mkdir(parents=True)
        (directory / "__init__.py").write_text("value = 1\n")
    adapter = infer_adapter(source, "demo", "1.0")
    assert adapter.layout == "multi-package"
    assert adapter.modules == ("demo", "demo_helpers")


def test_native_wheel_merge_preserves_project_contents_and_rewrites_metadata(tmp_path):
    import zipfile
    from packaging.tags import sys_tags
    from packaging.utils import parse_wheel_filename

    public = tmp_path / "demo_dist-1.0-py3-none-any.whl"
    tag = next(iter(sys_tags()))
    native = tmp_path / f"native-1.0-{tag.interpreter}-{tag.abi}-{tag.platform}.whl"
    with zipfile.ZipFile(public, "w") as archive:
        project_entries = {
            "demo/__init__.py": b"value = 1\n", "demo/data.json": b"{}\n",
            "demo_dist-1.0.dist-info/METADATA": b"Metadata-Version: 2.1\nName: demo-dist\nVersion: 1.0\n",
            "demo_dist-1.0.dist-info/WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
        project_entries["demo_dist-1.0.dist-info/RECORD"] = _wheel_record(
            project_entries, "demo_dist-1.0.dist-info/RECORD")
        for name, content in project_entries.items():
            archive.writestr(name, content)
    with zipfile.ZipFile(native, "w") as archive:
        native_entries = {
            f"demo/_portlab_native{sysconfig.get_config_var('EXT_SUFFIX')}": b"native",
            "native-1.0.dist-info/METADATA": b"",
            "native-1.0.dist-info/WHEEL": f"Wheel-Version: 1.0\nTag: {tag}\n".encode()}
        native_entries["native-1.0.dist-info/RECORD"] = _wheel_record(
            native_entries, "native-1.0.dist-info/RECORD")
        for name, content in native_entries.items():
            archive.writestr(name, content)
    merged = merge_native_wheel(public, native, "demo._portlab_native", tmp_path / "out")
    _, _, _, tags = parse_wheel_filename(merged.name)
    assert tag in tags
    with zipfile.ZipFile(merged) as archive:
        assert archive.read("demo/data.json") == b"{}\n"
        assert archive.read("demo_dist-1.0.dist-info/METADATA").startswith(b"Metadata-Version")
        wheel = archive.read("demo_dist-1.0.dist-info/WHEEL").decode()
        assert "Root-Is-Purelib: false" in wheel
        assert f"Tag: {tag}" in wheel
        assert f"demo/_portlab_native{sysconfig.get_config_var('EXT_SUFFIX')}" in archive.namelist()
        rows = list(csv.reader(io.StringIO(archive.read("demo_dist-1.0.dist-info/RECORD").decode())))
        assert {row[0] for row in rows} == set(archive.namelist())


def test_canonicalize_wheel_archive_removes_build_time_only_differences(tmp_path):
    import zipfile

    wheels = [tmp_path / "first.whl", tmp_path / "second.whl"]
    entries = {"demo/__init__.py": b"value = 1\n", "demo/_native.so": b"native bytes"}
    for wheel, timestamp in zip(wheels, ((2026, 11, 12, 11, 25, 0),
                                        (2026, 11, 12, 12, 47, 22))):
        with zipfile.ZipFile(wheel, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, content in entries.items():
                info = zipfile.ZipInfo(name, date_time=timestamp)
                info.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(info, content)

    assert hashlib.sha256(wheels[0].read_bytes()).digest() != hashlib.sha256(wheels[1].read_bytes()).digest()
    for wheel in wheels:
        canonicalize_wheel_archive(wheel)

    assert hashlib.sha256(wheels[0].read_bytes()).digest() == hashlib.sha256(wheels[1].read_bytes()).digest()
    for wheel in wheels:
        with zipfile.ZipFile(wheel) as archive:
            assert {name: archive.read(name) for name in archive.namelist()} == entries
            assert all(info.date_time == (1980, 1, 1, 0, 0, 0) for info in archive.infolist())
    assert wheel_content_sha256(wheels[0]) == wheel_content_sha256(wheels[1])


def test_retained_wheel_rebuild_requires_same_members_and_installation_evidence(tmp_path):
    import zipfile

    search_wheel, rebuilt_wheel = tmp_path / "search.whl", tmp_path / "rebuilt.whl"
    for wheel, timestamp in ((search_wheel, (2026, 11, 12, 11, 25, 0)),
                             (rebuilt_wheel, (2026, 11, 12, 12, 47, 22))):
        with zipfile.ZipFile(wheel, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            info = zipfile.ZipInfo("demo/__init__.py", date_time=timestamp)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, b"value = 1\n")

    search_hash = hashlib.sha256(search_wheel.read_bytes()).hexdigest()
    equivalent = _retained_wheel_rebuild_equivalence(
        search_wheel, rebuilt_wheel, search_hash, "search-installed-site", "rebuilt-installed-site")
    assert equivalent is not None
    assert equivalent["search_wheel_sha256"] == search_hash
    assert equivalent["rebuilt_wheel_sha256"] == hashlib.sha256(rebuilt_wheel.read_bytes()).hexdigest()
    assert not equivalent["installed_site_sha256_equal"]

    assert _retained_wheel_rebuild_equivalence(
        search_wheel, rebuilt_wheel, search_hash, "old-installed-site", "") is None
    with zipfile.ZipFile(rebuilt_wheel, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("demo/__init__.py", b"value = 2\n")
    assert _retained_wheel_rebuild_equivalence(
        search_wheel, rebuilt_wheel, search_hash, "search-installed-site", "rebuilt-installed-site") is None


def test_review_resume_restores_best_checkpoint_with_bounded_plateau_state(monkeypatch):
    class FakeGit:
        def head(self):
            return "working-checkpoint"

    restored = []
    monkeypatch.setattr(workflow_writer, "_restore_candidate_outputs",
                        lambda git, commit, outputs: restored.append((git, commit, outputs)))

    did_restore = _restore_review_checkpoint_if_needed(FakeGit(), {
        "phase": "review_pending", "no_gain_streak": 2, "best_commit": "retained-best"},
        ["candidate/pkg.py"])

    assert did_restore
    assert len(restored) == 1
    assert restored[0][0].head() == "working-checkpoint"
    assert restored[0][1:] == ("retained-best", ["candidate/pkg.py"])


def test_review_rejection_reactivates_within_bounded_writer_fix_rounds():
    state = {"phase": "complete", "terminal_state": "implementation_review_rejected",
        "stop_reason": "independent_review_rejected", "no_gain_streak": 1,
        "review_fix_rounds": 1}

    assert _reactivate_review_repair(state)
    assert state["phase"] == "review_pending"
    assert state["no_gain_streak"] == 2
    assert state["stop_reason"] is None
    assert state["terminal_state"] is None
    assert _reactivate_review_repair({**state, "phase": "complete",
        "terminal_state": "implementation_review_rejected", "review_fix_rounds": 6})
    assert not _reactivate_review_repair({**state, "phase": "complete",
        "terminal_state": "implementation_review_rejected", "review_fix_rounds": 7})


def test_review_fix_output_gate_accepts_declared_native_source_only():
    declared = {"candidate/inflection/__init__.py", "candidate/native/src/lib.rs",
        "candidate/native/Cargo.toml", "candidate/native/Cargo.lock"}

    assert _worker_changes_within_declared_outputs(
        ["candidate/native/src/lib.rs"], declared)
    assert not _worker_changes_within_declared_outputs(
        ["candidate/native/src/lib.rs", "reference/inflection/__init__.py"], declared)


def test_review_fix_failure_evidence_carries_workload_mismatch_forward():
    performance = {"outputs_equivalent": False,
        "native_calls_verified": True, "native_call_diagnostics": [],
        "comparison": {"cases": []}}

    evidence = _review_fix_failure_evidence("search_benchmark",
        changed=["candidate/native/src/lib.rs"], verification={"wheel": {"passed": True}},
        performance=performance)

    assert evidence["stage"] == "search_benchmark"
    assert evidence["changed_paths"] == ["candidate/native/src/lib.rs"]
    assert evidence["performance"]["outputs_equivalent"] is False


@pytest.mark.parametrize("receipt", [None, {}, {"returncode": 0},
    {"returncode": "0", "timed_out": False},
    {"returncode": 0, "timed_out": "false"},
    {"returncode": 0, "timed_out": False, "error": "tool failed"},
    {"returncode": 1, "timed_out": False},
    {"returncode": 0, "timed_out": True}])
def test_review_fix_verification_rejects_failed_or_incomplete_receipts(receipt):
    assert _verification_receipt_failed(receipt)


def test_review_fix_verification_accepts_complete_success_receipt():
    assert not _verification_receipt_failed({"returncode": 0, "timed_out": False})


def test_review_resume_state_only_matches_pending_bounded_repair(tmp_path):
    task = tmp_path / ".tasks/project-worker-run/runs/controller"
    task.mkdir(parents=True)
    state_path = task / "optimizer-state.json"
    state_path.write_text(json.dumps({"phase": "complete",
        "terminal_state": "implementation_review_rejected", "review_fix_rounds": 2}))

    assert _review_repair_resume_state(tmp_path, "run", 4)
    assert not _review_repair_resume_state(tmp_path, "run", 2)
    state_path.write_text(json.dumps({"phase": "review_fix", "review_fix_rounds": 6}))
    assert _review_repair_resume_state(tmp_path, "run", 7)


def test_native_call_summary_labels_per_invocation_and_aggregate_units():
    manifest = {"workloads": [{"id": "native", "native_required": True,
        "native_calls_per_call": 1}, {"id": "fallback", "native_required": False,
        "native_calls_per_call": 0}]}
    calls = {"native": [{"delta": 3}, {"delta": 4}],
        "fallback": [{"delta": 0}, {"delta": 0}]}

    summary = _native_call_summary(calls, manifest, timing_batches=3)

    assert summary == [
        {"workload_id": "native", "required_calls_per_public_invocation": 1,
         "timed_invocations_per_process": 3, "expected_calls_across_timing_batches": 3,
         "observed_calls_across_timing_batches": [3, 4], "all_processes_match": False},
        {"workload_id": "fallback", "required_calls_per_public_invocation": 0,
         "timed_invocations_per_process": 3, "expected_calls_across_timing_batches": 0,
         "observed_calls_across_timing_batches": [0, 0], "all_processes_match": True}]


def test_load_project_detects_reference_tampering(tmp_path):
    spec = prepare_project(str(project_source(tmp_path)), root=tmp_path / "controller")
    (Path(spec.root) / "reference/demo/__init__.py").write_text("# changed\n")
    with pytest.raises(ValueError, match="pinned reference source changed"):
        load_project(spec.id, root=tmp_path / "controller")


def test_load_project_hash_ignores_runtime_generated_bytecode(tmp_path):
    spec = prepare_project(str(project_source(tmp_path)), root=tmp_path / "controller")
    cache = Path(spec.root) / "reference/demo/__pycache__"
    cache.mkdir()
    (cache / "__init__.cpython-312.pyc").write_bytes(b"runtime cache")

    assert load_project(spec.id, root=tmp_path / "controller").source_hash == spec.source_hash


def test_workload_validation_and_stable_hash():
    value = {"schema_version": 1, "workloads": [{"id": "common", "module": "demo",
        "function": "value", "role": "primary", "args": [2], "kwargs": {}}]}
    assert workload_hash(value) == workload_hash(json.loads(json.dumps(value)))
    candidate_expectations = {"schema_version": 1, "workloads": [{**value["workloads"][0],
        "native_calls_per_call": 3, "native_required": True}]}
    assert _public_workload_hash(candidate_expectations) == _public_workload_hash(value)
    assert workload_hash(candidate_expectations) != workload_hash(value)
    changed_input = {"schema_version": 1, "workloads": [{**value["workloads"][0], "args": [3]}]}
    assert _public_workload_hash(changed_input) != _public_workload_hash(value)
    with pytest.raises(ValueError, match="at least one public-API workload"):
        validate_workloads({"schema_version": 1, "workloads": []})
    regression_only = {"schema_version": 1, "workloads": [{**value["workloads"][0],
        "id": "boundary", "role": "regression", "case": "boundary"}]}
    with pytest.raises(ValueError, match="at least one primary"):
        validate_workloads(regression_only)
    probed = validate_workloads(regression_only, require_primary=False)
    assert probed["workloads"][0]["role"] == "regression"
    assert workload_hash(regression_only, require_primary=False) == workload_hash(
        probed, require_primary=False)


def test_suite_hotspots_are_ranked_but_cannot_establish_a_stop():
    report = {"hotspots": [{"path": f"demo/{i}.py", "line": 1, "function": str(i),
                            "cumulative_seconds": 1} for i in range(10)], "allocation_sites": []}
    result = rank_hotspots(report)
    assert len(result["opportunities"]) == 10
    assert not result["stop"]
    assert "end_to_end_return" not in result["opportunities"][0]


def test_cumulative_ranked_search_skips_only_regions_with_terminal_results(tmp_path):
    inventory = [
        {"file": "reference/src/demo.py", "function": "first", "id": "model-label-a"},
        {"file": "src/demo.py", "function": "second", "id": "model-label-b"},
        {"file": "src/demo.py", "function": "third", "id": "model-label-c"},
    ]
    assert _next_ranked_region(inventory, []) is inventory[0]
    assert _next_ranked_region(inventory, ["src/demo.py::first"]) is inventory[1]
    # The in-flight region is not a next region when deciding whether to advance.
    assert _next_ranked_region(inventory, ["src/demo.py::first", "src/demo.py::second",
                                           "src/demo.py::third"]) is None
    assert _next_ranked_region(inventory, ["src/demo.py::first", "src/demo.py::second"]) is inventory[2]
    assert _next_ranked_region(inventory, ["src/demo.py::first", "src/demo.py::second",
                                            "src/demo.py::third"]) is None

    spec = SimpleNamespace(id="demo", source_hash="source", configuration_hash="config",
                           guide_hash="guide")
    path, state = _optimizer_state(tmp_path, spec, "run", "workload", "base")
    _complete_optimizer_region(path, state, "src/demo.py::first", "candidate_not_retained",
                               provisional_speedup_ci95_lower=1.005)
    _, resumed = _optimizer_state(tmp_path, spec, "run", "workload", "base")
    assert _next_ranked_region(inventory, resumed["completed_regions"]) is inventory[1]
    assert resumed["region_results"]["src/demo.py::first"]["outcome"] == "candidate_not_retained"


def test_same_run_resume_keeps_the_exact_writer_frozen_mix(tmp_path):
    from harness.project_workloads import _workload
    from harness.project_analysis import workload_hash
    manifest = {"schema_version": 1, "workloads": [
        _workload({"module": "demo", "function": "first", "args": [], "kwargs": {}},
                  "primary", 1, "valid")
    ]}
    task_bundle = tmp_path / "runs/bundle"
    task_bundle.mkdir(parents=True)
    (task_bundle / "frozen-workloads.json").write_text(json.dumps(manifest))
    (task_bundle / "frozen-workloads.lock.json").write_text(
        json.dumps({"sha256": workload_hash(manifest)}))
    resumed, digest = _resumed_frozen_task_manifest(task_bundle)
    assert resumed == manifest
    assert digest == workload_hash(manifest)
    changed = {"schema_version": 1, "workloads": [
        _workload({"module": "demo", "function": "later", "args": [], "kwargs": {}},
                  "primary", 2, "valid")
    ]}
    assert changed != resumed
    (task_bundle / "frozen-workloads.lock.json").write_text(json.dumps({"sha256": "stale"}))
    with pytest.raises(ValueError, match="invalid frozen workload lock"):
        _resumed_frozen_task_manifest(task_bundle)


def test_two_rounds_without_speedup_finish_the_session(tmp_path):
    inventory = [
        {"file": "src/demo.py", "function": "first"},
        {"file": "src/demo.py", "function": "second"},
    ]
    spec = SimpleNamespace(id="demo", source_hash="source", configuration_hash="config",
                           guide_hash="guide")
    path, state = _optimizer_state(tmp_path, spec, "run", "workload", "base")
    state["no_gain_streak"] = 2
    state["rounds"] = [
        {"round": index, "region_id": "src/demo.py::first", "receipt_hash": str(index),
         "gain": False, "outputs_equivalent": True, "native_calls_verified": True,
         "comparison": {"overall": {"speedup_ci95": [1.0, 1.0]}, "regressions": []}}
        for index in range(1, 5)]

    assert _search_round_action(state, inventory, "src/demo.py::first", 3) == "next"
    next_region = _complete_ranked_region_and_advance(path, state, inventory,
        "src/demo.py::first", "candidate_not_retained", rounds_without_gain=2)
    _, resumed = _optimizer_state(tmp_path, spec, "run", "workload", "base")

    assert next_region is inventory[1]
    assert resumed["completed_regions"] == ["src/demo.py::first"]
    assert resumed["region_results"]["src/demo.py::first"]["rounds_without_gain"] == 2
    assert resumed["phase"] == "searching-ranked-regions"
    assert resumed["terminal_state"] is None
    assert _next_ranked_region(inventory, resumed["completed_regions"]) is inventory[1]


def test_retained_candidate_is_reviewed_at_the_run_limit():
    inventory = [{"file": "src/demo.py", "function": "first"}]
    state = {"best_wheel_sha256": "wheel",
             "search_measurements": [{"region_id": "previous-operation"}] * 15}
    assert _search_round_action(state, inventory, "src/demo.py::first", 3) == "continue"
    state["search_measurements"].append({"region_id": "previous-operation"})
    assert _search_round_action(state, inventory, "src/demo.py::first", 3) == "review"
    state["best_wheel_sha256"] = None
    assert _search_round_action(state, inventory, "src/demo.py::first", 3) == "stop"


def test_partial_gain_continues_until_operation_allowance_or_members_are_done():
    region = "src/demo.py::first"
    inventory = [{"file": "src/demo.py", "function": name} for name in ("first", "second")]
    state = {"best_wheel_sha256": "wheel", "pending_member_ids": ["helper"],
             "rounds": [{"region_id": region, "gain": True, "outputs_equivalent": True,
                         "native_calls_verified": True, "comparison": {}}],
             "search_measurements": [{"region_id": region}]}
    assert _search_round_action(state, inventory, region, 3) == "continue"
    state["pending_member_ids"] = []
    assert _search_round_action(state, inventory, region, 3) == "next"
    state["pending_member_ids"] = ["helper"]
    state["search_measurements"] *= 4
    assert _search_round_action(state, inventory, region, 3) == "next"


def test_region_failure_skips_forward_until_the_session_plateaus():
    inventory = [
        {"file": "src/demo.py", "function": "first"},
        {"file": "src/demo.py", "function": "second"},
    ]
    open_search = {"no_gain_streak": 0, "completed_regions": [], "best_wheel_sha256": "wheel"}
    plateau = {"no_gain_streak": 2, "completed_regions": [], "best_wheel_sha256": "wheel"}
    exhausted = {"no_gain_streak": 0, "completed_regions": ["src/demo.py::second"]}

    assert _region_failure_action(open_search, inventory, "src/demo.py::first") == "next"
    assert _region_failure_action(plateau, inventory, "src/demo.py::first") == "next"
    assert _region_failure_action(exhausted, inventory, "src/demo.py::first") == "terminal"


def test_writer_pause_reuses_the_session_without_a_new_attempt():
    events = [{"kind": "message", "payload": {"session": "project-writer-round-1-0", "message": {}}},
              {"kind": "response_limit", "payload": {"session": "project-writer-round-1-0"}}]

    session, reused = _select_writer_session("project-writer-round-1", events)

    assert session == "project-writer-round-1-0"
    assert reused is True


def test_final_confirmation_allows_one_repair_then_stops():
    missed = {"final_gate_passed": False, "candidate_wheel_sha256": "wheel"}
    passed = {"final_gate_passed": True, "candidate_wheel_sha256": "wheel"}

    assert _final_confirmation_action(0, missed, "wheel") == "repair"
    assert _final_confirmation_action(1, missed, "wheel") == "stop"
    assert _final_confirmation_action(0, passed, "wheel") == "accept"
    assert _final_confirmation_action(0, passed, "other") == "repair"


def test_build_and_tests_use_a_longer_timeout_than_check():
    assert _project_command_timeout("check", 300) == 300
    assert _project_command_timeout("clippy", 300) == 300
    assert _project_command_timeout("wheel", 300) == 900
    assert _project_command_timeout("mapped_tests", 300) == 900


def test_finished_acceleration_is_reused_for_the_same_fingerprints(tmp_path):
    from harness.store import Store
    store = Store(tmp_path / "runs")
    spec = SimpleNamespace(id="demo", source_hash="source", guide_hash="guide",
                           configuration_hash="config", workload_hash="work")
    store.create("abc123456789", {"project_id": "demo", "source_hash": "source",
        "guide_hash": "guide", "configuration_hash": "config", "workload_hash": "work",
        "discovery_evidence_version": workflow_discovery.DISCOVERY_EVIDENCE_VERSION})
    store.state("abc123456789", "no_worthwhile_hotspot")
    store.event("abc123456789", "project_result", {"stop_reason": "two rounds"})

    reused = finished_acceleration_result(spec, store)
    resumed = finished_acceleration_result(spec, store, "abc123456789")
    spec.configuration_hash = "changed"
    fresh = finished_acceleration_result(spec, store)

    assert reused["state"] == "no_worthwhile_hotspot"
    assert reused["reused"] is True
    assert reused["stop_reason"] == "two rounds"
    assert resumed["run_id"] == "abc123456789"
    assert fresh is None
    store.close()


def test_legacy_no_gain_cache_is_invalidated_by_discovery_evidence_version(tmp_path):
    from harness.store import Store
    store = Store(tmp_path / "runs")
    spec = SimpleNamespace(id="demo", source_hash="source", guide_hash="guide",
                           configuration_hash="config", workload_hash="work")
    store.create("legacy123456", {"project_id": "demo", "source_hash": "source",
        "guide_hash": "guide", "configuration_hash": "config", "workload_hash": "work"})
    store.state("legacy123456", "no_worthwhile_hotspot")
    assert finished_acceleration_result(spec, store) is None
    store.close()


def test_blocked_writer_is_recorded_and_advances_ranked_search(tmp_path):
    inventory = [
        {"file": "src/demo.py", "function": "first"},
        {"file": "src/demo.py", "function": "second"},
    ]
    spec = SimpleNamespace(id="demo", source_hash="source", configuration_hash="config",
                           guide_hash="guide")
    path, state = _optimizer_state(tmp_path, spec, "run", "workload", "base")

    following = _complete_blocked_writer_region(path, state, inventory,
        "src/demo.py::first", {"status": "blocked", "blockers": ["cannot preserve Unicode semantics"]})
    _, resumed = _optimizer_state(tmp_path, spec, "run", "workload", "base")

    assert following is inventory[1]
    assert resumed["completed_regions"] == ["src/demo.py::first"]
    assert resumed["region_results"]["src/demo.py::first"]["outcome"] == "writer_blocked"
    assert resumed["region_results"]["src/demo.py::first"]["writer_blockers"] == [
        "cannot preserve Unicode semantics"]


def test_submitted_writer_blocker_is_detected_from_result_status():
    assert _writer_report_is_blocked(SimpleNamespace(status="submitted",
        result={"status": "blocked", "blockers": ["unimplemented"]}))
    assert not _writer_report_is_blocked(SimpleNamespace(status="blocked", result=None))


def test_no_worthwhile_inventory_returns_terminal_payload_before_worker_setup():
    profile = {"workload_decision_state": "no-worthwhile-opportunity"}
    plan = {"schema": DISCOVERY_SCHEMA, "decision_state": "no-measured-primary-work",
            "opportunities": [], "stop_reason": "no measured primary time"}
    workloads = {"workloads": [{"id": "primary"}]}

    payload = workflow_profiling._terminal_no_worthwhile_payload(
        profile, plan, "source", "frozen-workload", workloads)

    assert payload["source_hash"] == "source"
    assert payload["workload_hash"] == "frozen-workload"
    assert payload["workloads"] == workloads
    assert payload["remaining_hotspots"] == []
    assert payload["reason"] == plan["stop_reason"]
    assert workflow_profiling._terminal_no_worthwhile_payload(
        {"workload_decision_state": "no-worthwhile-opportunity"},
        {"schema": DISCOVERY_SCHEMA, "decision_state": "actionable", "opportunities": []},
        "source", "frozen-workload", workloads) is None


def test_workload_profile_maps_lambda_cost_to_its_enclosing_function(tmp_path):
    source = tmp_path / "demo.py"
    source.write_text('''import re
def camelize(value):
    return re.sub(r"(?:^|_)(.)", lambda match: match.group(1).upper(), value)
''')
    module_name = f"profile_lambda_fixture_{tmp_path.name}"
    import importlib.util
    spec = importlib.util.spec_from_file_location(module_name, source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    report = profile_call(module.camelize, ("first_name" * 200,), {}, tmp_path)

    camelize = [row for row in report["hotspots"] if row["function"] == "camelize"]
    lambdas = [row for row in report["hotspots"] if row["function"] == "<lambda>"]
    assert camelize
    assert camelize[0]["line"] == 2
    assert camelize[0]["self_seconds"] >= 0
    assert lambdas
    assert lambdas[0]["self_seconds"] > 0


def test_project_writer_registry_cannot_run_benchmarks(tmp_path):
    registry = Registry(Jail(tmp_path, ["candidate"], ["candidate"]), None, None,
                        allowed_commands={"check", "clippy", "wheel", "mapped_tests", "smoke"})

    run_tool = next(tool for tool in registry.definitions() if tool["name"] == "run_cmd")
    assert "benchmark" not in run_tool["input_schema"]["properties"]["command_id"]["enum"]
    with pytest.raises(PermissionError, match="command unavailable in this worker role"):
        asyncio.run(registry.execute("run_cmd", {"command_id": "benchmark"}))


def test_paired_gate_needs_confidence_supported_five_percent_gain():
    workloads = {"schema_version": 1, "workloads": [{"id": "api", "module": "demo",
        "function": "value", "role": "primary", "args": [], "kwargs": {}}]}
    before = {"workloads": workloads, "results": [{"id": "api", "samples_ns": [100] * 9,
        "peak_rss_bytes": 1000, "peak_rss_samples": [1000] * 9}]}
    slight = {"workloads": workloads, "results": [{"id": "api", "samples_ns": [98] * 9,
        "peak_rss_bytes": 1000, "peak_rss_samples": [1000] * 9}]}
    good = {"workloads": workloads, "results": [{"id": "api", "samples_ns": [90] * 9,
        "peak_rss_bytes": 900, "peak_rss_samples": [900] * 9}]}
    assert not paired_compare(before, slight)["passed"]
    accepted = paired_compare(before, good)
    assert accepted["passed"]
    assert accepted["cases"][0]["memory_improvement_ci95"][0] <= accepted["cases"][0]["memory_improvement_ci95"][1]
    assert accepted["policy"]["gate_metric"] == "runtime"


def test_paired_gate_uses_all_four_hundred_five_process_pairs(monkeypatch):
    workloads = {"schema_version": 1, "workloads": [{"id": "api", "module": "demo",
        "function": "value", "role": "primary", "args": [], "kwargs": {}}]}
    before_samples = [100 + i for i in range(PROJECT_PAIRED_PROCESS_SAMPLES)]
    after_samples = [80 + i for i in range(PROJECT_PAIRED_PROCESS_SAMPLES)]
    before = {"workloads": workloads, "results": [{"id": "api", "samples_ns": before_samples,
        "peak_rss_bytes": 1000, "peak_rss_samples": [1000] * PROJECT_PAIRED_PROCESS_SAMPLES}]}
    after = {"workloads": workloads, "results": [{"id": "api", "samples_ns": after_samples,
        "peak_rss_bytes": 1000, "peak_rss_samples": [1000] * PROJECT_PAIRED_PROCESS_SAMPLES}]}
    observed = []
    original = paired_ratios

    def capture(left, right, **kwargs):
        observed.append((len(left), len(right)))
        return original(left, right, **kwargs)

    monkeypatch.setattr("harness.project_analysis.paired_ratios", capture)

    report = paired_compare(before, after)

    assert observed == [(PROJECT_PAIRED_PROCESS_SAMPLES, PROJECT_PAIRED_PROCESS_SAMPLES)]
    assert report["overall"]["speedup_ci95"][0] > 1 / .95
    assert report["passed"]


def test_search_keeps_inconclusive_fallback_candidates_for_strict_final_confirmation():
    from harness.project_run_state import _search_candidate_gain

    performance = {"outputs_equivalent": True, "native_calls_verified": True,
        "comparison": {"overall": {"speedup_ci95": [1.02, 1.03]},
                       "regressions": [], "timing_calibration_incomplete": [],
                       "inconclusive_regression_cases": ["fallback"]}}
    assert _search_candidate_gain(performance)

    performance["comparison"]["regressions"] = ["fallback"]
    assert not _search_candidate_gain(performance)
    performance["comparison"]["regressions"] = []
    performance["comparison"]["overall"]["speedup_ci95"] = [1.005, 1.03]
    assert not _search_candidate_gain(performance)


def test_search_uses_eighty_one_pairs_and_final_confirmation_uses_four_hundred_five():
    assert PROJECT_SEARCH_PROCESS_SAMPLES == 81
    assert PROJECT_PAIRED_PROCESS_SAMPLES == 405


def test_linux_benchmark_worker_pins_to_one_allowed_cpu(monkeypatch):
    selected = []
    monkeypatch.setattr(project_benchmark.os, "sched_getaffinity",
                        lambda pid: {2, 5} if not selected else {selected[0]}, raising=False)
    monkeypatch.setattr(project_benchmark.os, "sched_setaffinity",
                        lambda pid, cpus: selected.append(next(iter(cpus))), raising=False)

    result = pin_benchmark_process()

    assert selected == [2]
    assert result == {"available": True, "pinned": True, "cpus": [2]}


def test_paired_gate_does_not_call_uncertain_point_slowdown_a_supported_regression(monkeypatch):
    workloads = {"schema_version": 1, "workloads": [{"id": "small", "module": "demo",
        "function": "value", "role": "primary", "args": [], "kwargs": {}}]}
    before = {"workloads": workloads, "results": [{"id": "small", "samples_ns": [100] * 9,
        "peak_rss_bytes": 1000}]}
    candidate = {"workloads": workloads, "results": [{"id": "small", "samples_ns": [100] * 9,
        "peak_rss_bytes": 1000}]}
    monkeypatch.setattr("harness.project_analysis.paired_ratios", lambda *_: (0.86, [0.73, 1.03]))

    report = paired_compare(before, candidate)

    assert not report["cases"][0]["regression_supported"]
    assert report["cases"][0]["regression_speedup_threshold"] == pytest.approx(1 / 1.05)
    assert report["regressions"] == []
    assert report["policy"]["regression_rule"].startswith("a final pass requires the lower endpoint")


def test_process_peak_rss_is_diagnostic_not_a_workload_gate():
    workloads = {"schema_version": 1, "workloads": [{"id": "api", "module": "demo",
        "function": "value", "role": "primary", "args": [], "kwargs": {}}]}
    before = {"workloads": workloads, "results": [{"id": "api", "samples_ns": [100] * 9,
        "peak_rss_bytes": 28_000_000, "peak_rss_samples": [28_000_000] * 9}]}
    candidate = {"workloads": workloads, "results": [{"id": "api", "samples_ns": [100] * 9,
        "peak_rss_bytes": 17_000_000, "peak_rss_samples": [17_000_000] * 9}]}
    report = paired_compare(before, candidate)
    assert not report["passed"]
    assert not report["accepted_metrics"]
    assert report["policy"]["peak_rss_status"].startswith("process-level diagnostic")


def test_research_profile_separates_unprofiled_baseline_from_instrumented_failure():
    spec = SimpleNamespace(adapter={"modules": ["demo"], "module_file": None},
        import_root="src", package="demo", source_hash="source", configuration_hash="config",
        workload_hash="workloads")
    reference = {"passed": True, "pytest_exit": 0, "profiled_test_run_passed": False,
        "profiled_test_run_exit": 1, "profiled_test_run_output": "timing threshold exceeded",
        "hotspots": [], "allocation_sites": []}

    profile = research_profile(spec, reference)

    assert profile["baseline_passed"]
    assert profile["profiled_test_run_passed"] is False
    assert profile["baseline_evidence"] == {
        "authoritative_unprofiled_suite_passed": True,
        "instrumented_profile_suite_passed": False,
        "instrumented_run_is_diagnostic_only": True,
        "instrumented_returncode": 1,
        "instrumented_failure_output": "timing threshold exceeded",
    }


def test_construct_worker_branch_is_scaffolded_and_resumable(tmp_path):
    source = tmp_path / "construct"
    package = source / "construct"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("def value(x):\n    return x + 1\n")
    tests = source / "tests"
    tests.mkdir()
    (tests / "test_value.py").write_text("def test_value():\n    from construct import value\n    assert value(1) == 2\n")
    (source / "pyproject.toml").write_text('[project]\nname = "construct"\nversion = "1.0"\n')
    controller = tmp_path / "controller"
    spec = prepare_project(str(source), root=controller)
    approve_project_guide(spec.id, "test", controller)

    task, writer_base = _prepare_writer_task(spec, "offline-test")
    assert (task / "candidate/native/Cargo.toml").is_file()
    cargo_manifest = (task / "candidate/native/Cargo.toml").read_text()
    assert 'name = "_portlab_native"' in cargo_manifest
    assert '_construct_rs' not in cargo_manifest
    assert (task / "candidate/native/Cargo.lock").is_file()
    assert (task / "candidate/native/src/lib.rs").is_file()
    assert Git(task).head() == writer_base
    assert Git(task).changed(writer_base) == []

    resumed_task, resumed_base = _prepare_writer_task(spec, "offline-test")
    assert resumed_task == task
    assert resumed_base == writer_base
    assert Git(task).changed(writer_base) == []


def test_worker_preserves_native_adapter_already_in_candidate(tmp_path):
    source = tmp_path / "construct-existing-native"
    package = source / "construct"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("def value(x):\n    return x + 1\n")
    (source / "pyproject.toml").write_text('[project]\nname = "construct"\nversion = "1.0"\n')
    controller = tmp_path / "controller"
    spec = prepare_project(str(source), root=controller)
    approve_project_guide(spec.id, "test", controller)
    native = Path(spec.root) / "candidate/native"
    (native / "src").mkdir(parents=True)
    (native / "Cargo.toml").write_text('[package]\nname = "_portlab_native"\nversion = "0.1.0"\n')
    (native / "Cargo.lock").write_text("existing locked adapter\n")
    original_lib = "// already ported implementation\n"
    (native / "src/lib.rs").write_text(original_lib)
    Git(Path(spec.root)).checkpoint("candidate/native", "Add existing native implementation")

    task, _ = _prepare_writer_task(spec, "existing-native")
    assert (task / "candidate/native/src/lib.rs").read_text() == original_lib
    assert (task / "candidate/native/Cargo.lock").read_text() == "existing locked adapter\n"


def test_worker_recovers_worktree_created_before_task_record(tmp_path):
    source = tmp_path / "construct-interrupted-worker"
    package = source / "construct"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("def value(x):\n    return x + 1\n")
    (source / "pyproject.toml").write_text('[project]\nname = "construct"\nversion = "1.0"\n')
    controller = tmp_path / "controller"
    spec = prepare_project(str(source), root=controller)
    approve_project_guide(spec.id, "test", controller)

    run_id = "interrupted-worker"
    project_root = Path(spec.root)
    project_git = Git(project_root)
    base = project_git.head()
    task_root = project_root / ".tasks" / f"project-worker-{run_id}"
    project_git._run("worktree", "add", "-b", f"port/project-worker-{run_id}", str(task_root), base)
    for name in ("OPTIMIZING.md", "project.json", "guide-approval.json"):
        shutil.copyfile(project_root / name, task_root / name)
        Git(task_root).checkpoint(name, "Record approved project metadata")
    (task_root / "candidate/native").mkdir(parents=True)

    recovered, writer_base = _prepare_writer_task(spec, run_id)
    assert recovered == task_root
    assert (task_root / "candidate/native/src/lib.rs").is_file()
    metadata = json.loads((task_root / "runs/controller/project-task.json").read_text())
    assert metadata["parent_base"] == base
    assert metadata["writer_base"] == writer_base


def test_benchmark_records_native_calls_for_every_timed_sample(tmp_path, monkeypatch):
    calls = SimpleNamespace(value=0)
    module = ModuleType("fake_native_project")
    extension_name = module.__name__ + "._portlab_native"
    extension = ModuleType(extension_name)
    extension.__file__ = str(tmp_path / ("_portlab_native" + sysconfig.get_config_var("EXT_SUFFIX")))
    extension.fast_call_count = lambda: calls.value
    monkeypatch.setitem(sys.modules, extension_name, extension)
    monkeypatch.setenv("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME", extension_name)

    def accelerated(value):
        calls.value += 1
        return value + 1

    module.value = accelerated
    monkeypatch.setitem(sys.modules, module.__name__, module)
    manifest = tmp_path / "workload.json"
    manifest.write_text(json.dumps({"schema_version": 1, "workloads": [{
        "id": "api", "module": module.__name__, "function": "value",
        "role": "primary", "args": [1], "kwargs": {}}]}))
    record = run_manifest(manifest)["results"][0]
    assert record["native_timed_calls"]["delta"] == 9
    assert record["native_timed_calls"]["expected"] == 9
    assert record["native_timed_calls"]["candidate_expected"] == 9
    assert record["native_timed_calls"]["candidate_calls_per_invocation"] == 1
    assert record["native_timed_calls"]["observed_calls_per_invocation"] == 1
    assert record["native_timed_calls"]["timed_invocations"] == 9
    assert record["native_timed_calls"]["extension_loaded"]
    assert record["route_observation"]["protocol"] == "dispatch-observation-v1"
    assert record["route_observation"]["candidate_extension_entries"] == 0
    assert record["route_observation"]["result_selection"] == "unknown-without-shim-marker"


def test_reference_baseline_separates_observed_from_candidate_native_calls(tmp_path, monkeypatch):
    module = ModuleType("fake_reference_project")
    module.value = lambda value: value + 1
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.delenv("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME", raising=False)
    manifest = tmp_path / "reference-workload.json"
    manifest.write_text(json.dumps({"schema_version": 1, "workloads": [{
        "id": "api", "module": module.__name__, "function": "value",
        "role": "primary", "args": [1], "kwargs": {},
        "native_required": True, "native_calls_per_call": 1}]}))

    calls = run_manifest(manifest)["results"][0]["native_timed_calls"]

    assert calls == {"delta": 0, "observed_calls_per_invocation": 0,
                     "timed_invocations": 9, "expected": 0, "candidate_expected": 9,
                     "candidate_calls_per_invocation": 1,
                     "symbols": {}, "extension_loaded": False, "timing_batch_aligned": True}
    route = run_manifest(manifest)["results"][0]["route_observation"]
    assert route["candidate_extension_entries"] == 0
    assert route["result_selection"] == "unknown-without-shim-marker"


def test_route_probe_records_only_explicit_dispatch_markers(tmp_path, monkeypatch):
    module = ModuleType("fake_route_marked_project")
    def value():
        marker = sys._portlab_route_marker
        marker("native_entry", "decode")
        marker("native_used", "decode")
        return {"value": 7}
    module.value = value
    monkeypatch.setitem(sys.modules, module.__name__, module)
    manifest = tmp_path / "route-marker-workload.json"
    manifest.write_text(json.dumps({"schema_version": 1, "workloads": [{
        "id": "api", "module": module.__name__, "function": "value",
        "role": "primary", "args": [], "kwargs": {}}]}))

    route = run_manifest(manifest, mode="smoke")["results"][0]["route_observation"]

    assert route["protocol"] == "dispatch-observation-v1"
    assert route["marker_events"] == [
        {"event": "native_entry", "operation": "decode"},
        {"event": "native_used", "operation": "decode"}]
    assert route["result_selection"] == "native_used"
    assert not hasattr(sys, "_portlab_route_marker")


@pytest.mark.parametrize("mode", ["smoke", "diagnostic"])
def test_route_probe_recognizes_extension_imported_inside_public_call(tmp_path, monkeypatch, mode):
    module = ModuleType("lazy_native_project")
    extension_name = module.__name__ + "._portlab_native"
    calls = SimpleNamespace(value=0)
    extension = ModuleType(extension_name)
    extension.__file__ = str(tmp_path / ("_portlab_native" + sysconfig.get_config_var("EXT_SUFFIX")))
    extension.fast_call_count = lambda: calls.value
    monkeypatch.setenv("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME", extension_name)
    monkeypatch.setattr(project_benchmark, "native_extension_names",
        lambda _observation: {"builtins"} if extension_name in sys.modules else set())

    def value():
        sys.modules[extension_name] = extension
        calls.value += 1
        marker = sys._portlab_route_marker
        marker("native_entry", "decode")
        marker("native_used", "decode")
        return len([7])

    module.value = value
    monkeypatch.setitem(sys.modules, module.__name__, module)
    manifest = tmp_path / f"lazy-native-{mode}.json"
    manifest.write_text(json.dumps({"schema_version": 1, "workloads": [{
        "id": "api", "module": module.__name__, "function": "value",
        "native_observation_module": module.__name__, "role": "primary",
        "args": [], "kwargs": {}, "native_required": True,
        "native_calls_per_call": 1}]}))

    record = run_manifest(manifest, mode=mode, minimum_batch_seconds=0.001)["results"][0]

    assert record["route_observation"]["marker_events"] == [
        {"event": "native_entry", "operation": "decode"},
        {"event": "native_used", "operation": "decode"}]
    assert record["route_observation"]["result_selection"] == "native_used"
    assert record["route_observation"]["candidate_extension_entries"] >= 1
    assert "builtins.len" in record["route_observation"]["candidate_extension_symbols"]
    assert record["route_observation"]["upstream_extension_symbols"] == {}
    if mode == "diagnostic":
        assert record["native_timed_calls"]["observed_calls_per_invocation"] == 1
        assert record["native_timed_calls"]["delta"] == record["native_timed_calls"]["expected"]


def test_reference_baseline_tolerates_only_missing_configured_candidate_observer(tmp_path, monkeypatch):
    module = ModuleType("fake_reference_with_candidate_observer")
    module.__path__ = []
    module.value = lambda value: value + 1
    monkeypatch.setitem(sys.modules, module.__name__, module)
    observer = module.__name__ + "._portlab_native"
    monkeypatch.setenv("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME", observer)
    manifest = tmp_path / "reference-observer-workload.json"
    manifest.write_text(json.dumps({"schema_version": 1, "workloads": [{
        "id": "api", "module": module.__name__, "function": "value",
        "native_observation_module": observer, "role": "primary",
        "args": [1], "kwargs": {}, "native_required": True,
        "native_calls_per_call": 1}]}))

    calls = run_manifest(manifest, reference_baseline=True)["results"][0]["native_timed_calls"]

    assert calls["delta"] == 0
    assert calls["expected"] == 0
    assert calls["candidate_expected"] == 9
    assert not calls["extension_loaded"]
    with pytest.raises(ModuleNotFoundError, match=observer.replace(".", r"\.")):
        run_manifest(manifest)


def test_native_timing_evidence_counts_process_records_not_inner_calls():
    manifest = {"workloads": [
        {"id": "native", "native_required": True, "native_calls_per_call": 1},
        {"id": "fallback", "native_required": False, "native_calls_per_call": 0}]}
    native = {
        "native": [{"delta": 9, "expected": 9, "observed_calls_per_invocation": 1,
                    "timed_invocations": 9, "timing_batch_aligned": True} for _ in range(27)],
        "fallback": [{"delta": 0, "expected": 0, "observed_calls_per_invocation": 0,
                      "timed_invocations": 9, "timing_batch_aligned": True} for _ in range(27)]}

    assert _native_timing_evidence_verified(native, manifest, 27)
    assert not _native_timing_evidence_verified(native, manifest, 27 * 9)
    assert not _native_timing_evidence_verified({**native, "native": native["native"][:-1]}, manifest, 27)


def test_native_entry_point_attribution_is_required_per_timed_workload():
    manifest = {"workloads": [{"id": "primary", "native_required": True,
                               "native_calls_per_call": 1}]}
    observed = {"primary": [{"delta": 1, "expected": 1,
        "observed_calls_per_invocation": 1, "timed_invocations": 1,
        "timing_batch_aligned": True, "symbols": {"portlab_native.decode": 1}}]}
    assert _native_timing_evidence_verified(observed, manifest, 1, timing_batches=1,
                                             native_entry_points=["decode"])
    observed["primary"][0]["symbols"] = {"portlab_native.old_helper": 1}
    assert not _native_timing_evidence_verified(observed, manifest, 1, timing_batches=1,
                                                 native_entry_points=["decode"])


def test_native_smoke_gate_rejects_python_only_candidate_before_paired_measurement():
    manifest = {"workloads": [{"id": "primary", "role": "primary",
        "native_required": True, "native_calls_per_call": 1}]}
    baseline = {"results": [{"id": "primary", "result": {"value": 7}}]}
    candidate = {"results": [{"id": "primary", "result": {"value": 7},
        "native_timed_calls": {"delta": 0, "expected": 0,
            "observed_calls_per_invocation": 0, "timed_invocations": 9,
            "timing_batch_aligned": True}}]}

    result = _candidate_native_smoke_gate(candidate, baseline, manifest)

    assert result["outputs_equivalent"]
    assert not result["native_calls_verified"]
    assert not result["passed"]
    assert result["native_call_diagnostics"][0]["controller_required_total"] == 1


def test_native_smoke_gate_requires_new_symbols_beyond_retained_ones():
    manifest = {"workloads": [{"id": "primary", "role": "primary", "native_required": True,
                              "native_calls_per_call": 1}]}
    baseline = {"results": [{"id": "primary", "result": 7}]}
    candidate = {"results": [{"id": "primary", "result": 7, "native_timed_calls": {
        "delta": 1, "expected": 1, "observed_calls_per_invocation": 1, "timed_invocations": 1,
        "timing_batch_aligned": True, "symbols": {"demo._portlab_native.decode": 1}}}]}

    result = _candidate_native_smoke_gate(candidate, baseline, manifest, ["decode", "encode"],
                                          "demo._portlab_native", new_entry_points=["encode"])

    assert result["outputs_equivalent"]
    assert not result["passed"]
    assert result["native_call_diagnostics"] == [{"code": "new-native-symbol-not-observed", "entry_point": "encode"}]


def test_execute_workloads_collects_smoke_without_timing_samples(tmp_path, monkeypatch):
    import harness.project_analysis as project_analysis

    root = tmp_path / "project"
    bundle = root / "runs/bundle"
    bundle.mkdir(parents=True)
    manifest = {"schema_version": 1, "workloads": [{
        "id": "smoke", "module": "demo", "function": "value",
        "role": "primary", "args": [], "kwargs": {},
        "native_required": False, "native_calls_per_call": 0}]}
    (bundle / "frozen-workloads.json").write_text(json.dumps(manifest))

    report = {"results": [{"result": {"status": "return", "value": {"type": "int", "value": 1}},
        "samples_ns": [], "peak_rss_bytes": 1024, "native_timed_calls": {},
        "timing_batch_size": 1, "timing_calibration_seconds": 0.0,
        "timing_target_met": True}]}
    class FakeSandbox:
        def run(self, *args, **kwargs):
            return SimpleNamespace(returncode=0, output=json.dumps(report), timed_out=False)
    class FakeProfiler:
        def __init__(self, spec, extra_readable=()):
            self.scratch = root / "runs/project-sandbox"
            self.scratch.mkdir(parents=True, exist_ok=True)
            self.sandbox = FakeSandbox()
            self.timeout = 1
            self.output_chars = 1000
    monkeypatch.setattr(project_analysis, "ProjectProfiler", FakeProfiler)

    spec = SimpleNamespace(root=str(root), adapter={"extension_import_name": "demo._native"},
                           environment_lock={})
    result = project_analysis.execute_workloads(spec, manifest, "candidate", samples=1,
        package_root_override=root / "installed", timing_mode="smoke")

    assert result["results"][0]["samples_ns"] == []
    assert result["results"][0]["peak_rss_bytes"] == 1024


def test_discovery_keeps_result_file_when_sampler_exits_nonzero(tmp_path, monkeypatch):
    import harness.project_analysis as project_analysis

    root = tmp_path / "project"
    bundle = root / "runs/bundle"
    bundle.mkdir(parents=True)
    manifest = {"schema_version": 1, "workloads": [{
        "id": "discovery-format-1", "module": "demo", "function": "format",
        "role": "primary", "args": ["select 1"], "kwargs": {},
        "native_required": False, "native_calls_per_call": 0}]}
    (bundle / "frozen-workloads.json").write_text(json.dumps(manifest))
    report = {"benchmark_environment": {"pinned": True}, "results": [{
        "id": "discovery-format-1", "role": "primary",
        "result": {"status": "return", "value": {"type": "builtins.str", "value": "select 1"}},
        "samples_ns": [250000], "peak_rss_bytes": 4096, "native_timed_calls": {},
        "benchmark_launch_seconds": 0.2, "timing_batch_size": 1,
        "timing_calibration_seconds": 2.0, "timing_target_met": True,
        "discovery_profile": {"complete": True, "calls": {}, "arguments": {},
                              "returns": {}, "edges": []}}]}
    py_spy = project_analysis.ROOT / ".toolchain/py-spy/py-spy"
    created = False
    if not py_spy.is_file():
        py_spy.parent.mkdir(parents=True, exist_ok=True)
        py_spy.write_bytes(b"not-executed")
        created = True
    raw = b"bench.py:discovery_timed_region;loop (library.py:3) 1000\n"

    class FakeSandbox:
        def run(self, command, cwd=None, timeout=None, output_limit=None, log=None, extra_env=None):
            result_path = Path(command[command.index("--result-file") + 1])
            result_path.write_text(json.dumps(report))
            Path(command[command.index("--py-spy-output") + 1]).write_bytes(raw)
            return SimpleNamespace(returncode=1, output="py-spy: behind in sampling", timed_out=False)

    class FakeProfiler:
        def __init__(self, spec, extra_readable=()):
            self.scratch = root / "runs/project-sandbox"
            self.scratch.mkdir(parents=True, exist_ok=True)
            self.sandbox = FakeSandbox()
            self.timeout = 1
            self.output_chars = 1000

    monkeypatch.setattr(project_analysis, "ProjectProfiler", FakeProfiler)
    spec = SimpleNamespace(root=str(root), adapter={"extension_import_name": "demo._native"},
                           environment_lock={})
    try:
        result = project_analysis.execute_workloads(
            spec, manifest, "reference", samples=2, package_root_override=root / "installed",
            timing_mode="discovery", discovery_profile=True)
    finally:
        if created:
            py_spy.unlink(missing_ok=True)
    evidence = result["results"][0]["discovery_profile"]["py_spy"]
    assert evidence["complete"] is True
    assert len(evidence["repetitions"]) == 2
    assert all(row["sample_count"] == 1000 and row["complete"] is True for row in evidence["repetitions"])


def test_smoke_mode_keeps_initial_and_repeated_warm_calls_without_timing(tmp_path, monkeypatch):
    module = ModuleType("smoke_once_project")
    module.calls = 0

    def value(number):
        module.calls += 1
        return number + 1

    module.value = value
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.delenv("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME", raising=False)
    manifest = {"schema_version": 1, "workloads": [{
        "id": "one", "module": module.__name__, "function": "value",
        "role": "primary", "args": [4], "kwargs": {},
        "native_required": False, "native_calls_per_call": 0}]}
    path = tmp_path / "smoke-workloads.json"
    path.write_text(json.dumps(manifest))

    report = run_manifest(path, mode="smoke")
    record = report["results"][0]

    assert module.calls == 3
    assert [probe["phase"] for probe in record["smoke_observations"]] == ["initial", "warm-1", "warm-2"]
    assert record["result"]["value"]["value"] == 5
    assert record["samples_ns"] == []
    assert record["timing_calibration_seconds"] == 0
    assert record["measurement_mode"] == "smoke"
    assert record["native_timed_calls"]["timed_invocations"] == 1


def test_diagnostic_mode_uses_three_timed_batches_and_an_untimed_route_probe(tmp_path, monkeypatch):
    module = ModuleType("diagnostic_batch_project")
    module.value = lambda number: number + 1
    monkeypatch.setitem(sys.modules, module.__name__, module)
    path = tmp_path / "diagnostic-batch-workloads.json"
    path.write_text(json.dumps({"schema_version": 1, "workloads": [{
        "id": "one", "module": module.__name__, "function": "value",
        "role": "primary", "args": [4], "kwargs": {},
        "native_required": False, "native_calls_per_call": 0}]}))

    record = run_manifest(path, mode="diagnostic", minimum_batch_seconds=.001)["results"][0]

    assert len(record["samples_ns"]) == 3
    assert record["native_timed_calls"]["timed_invocations"] == 3
    assert record["route_observation"]["protocol"] == "dispatch-observation-v1"
    assert record["route_observation"]["candidate_extension_entries"] == 0


def test_benchmark_cli_accepts_diagnostic_mode(tmp_path, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(project_benchmark, "pin_benchmark_process", lambda: {"pinned": True})
    monkeypatch.setattr(project_benchmark, "run_manifest",
        lambda *args, **kwargs: calls.append(kwargs["mode"]) or {"results": []})
    workload = tmp_path / "cli-diagnostic-workload.json"
    workload.write_text(json.dumps({"schema_version": 1, "workloads": []}))

    assert project_benchmark.main(["--package-root", str(tmp_path), "--workload-file", str(workload),
                                   "--mode", "diagnostic"]) is None
    assert calls == ["diagnostic"]
    assert json.loads(capsys.readouterr().out)["benchmark_environment"] == {"cpu_affinity": {"pinned": True}}


def test_discovery_keeps_evidence_for_exception_outcomes(tmp_path, monkeypatch):
    import importlib.util
    from harness import project_benchmark

    path = tmp_path / "discovery_rejecting_project.py"
    path.write_text("def reject():\n    raise NotImplementedError('unsupported filter')\n")
    module_spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(module_spec)
    monkeypatch.setitem(sys.modules, path.stem, module)
    module_spec.loader.exec_module(module)
    monkeypatch.delenv("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME", raising=False)
    monkeypatch.setattr(project_benchmark, "discovery_timed_region", lambda *a: None)
    manifest = tmp_path / "reject-workloads.json"
    manifest.write_text(json.dumps({"schema_version": 1, "workloads": [{
        "id": "reject", "module": path.stem, "function": "reject", "role": "primary",
        "args": [], "kwargs": {}, "native_required": False}]}))
    record = run_manifest(manifest, mode="smoke", discovery_profile=True,
                          source_root=tmp_path)["results"][0]
    assert record["result"]["class"] == "builtins.NotImplementedError"
    assert record["result"]["message"] == "unsupported filter"
    if hasattr(sys, "monitoring"):
        assert record["discovery_profile"]["complete"] is True
        assert any("::reject:" in key for key in record["discovery_profile"]["calls"])


def test_smoke_records_fallback_and_exception_without_timing(tmp_path, monkeypatch):
    module = ModuleType("smoke_fallback_exception_project")
    module.fallback = lambda value: value
    module.reject = lambda: (_ for _ in ()).throw(ValueError("expected"))
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.delenv("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME", raising=False)
    path = tmp_path / "smoke-fallback-exception.json"
    path.write_text(json.dumps({"schema_version": 1, "workloads": [
        {"id": "fallback", "module": module.__name__, "function": "fallback",
         "role": "regression", "args": ["python"], "kwargs": {},
         "native_required": False, "native_calls_per_call": 0},
        {"id": "exception", "module": module.__name__, "function": "reject",
         "role": "regression", "args": [], "kwargs": {},
         "native_required": False, "native_calls_per_call": 0}]}))

    rows = run_manifest(path, mode="smoke")["results"]

    assert [row["result"]["status"] for row in rows] == ["return", "exception"]
    assert rows[0]["result"]["value"]["value"] == "python"
    assert rows[1]["result"]["class"] == "builtins.ValueError"
    assert all(row["samples_ns"] == [] and
               row["native_timed_calls"]["timed_invocations"] == 1 for row in rows)


def test_search_mode_uses_three_timing_batches(tmp_path, monkeypatch):
    module = ModuleType("search_mode_project")
    module.value = lambda number: number + 1
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.delenv("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME", raising=False)
    manifest = {"schema_version": 1, "workloads": [{
        "id": "one", "module": module.__name__, "function": "value",
        "role": "primary", "args": [4], "kwargs": {},
        "native_required": False, "native_calls_per_call": 0}]}
    path = tmp_path / "search-workloads.json"
    path.write_text(json.dumps(manifest))

    record = run_manifest(path, mode="search")["results"][0]

    assert len(record["samples_ns"]) == PROJECT_SEARCH_TIMING_BATCHES
    assert record["measurement_mode"] == "search"
    assert record["native_timed_calls"]["timed_invocations"] == PROJECT_SEARCH_TIMING_BATCHES


def test_optimizer_plateau_counts_only_distinct_round_receipts():
    state = {"round": 0, "rounds": [], "no_gain_streak": 0}
    receipts = [
        {"round": 1, "receipt_hash": "one", "gain": False},
        {"round": 2, "receipt_hash": "two", "gain": False},
    ]

    assert _record_optimizer_round(state, receipts[0])
    assert not _record_optimizer_round(state, receipts[0])
    assert state["no_gain_streak"] == 1
    assert _record_optimizer_round(state, receipts[1])
    assert state["no_gain_streak"] == 2
    assert not _record_optimizer_round(state, receipts[1])
    assert state["round"] == 2


def test_optimizer_gain_resets_plateau_streak():
    state = {"round": 2, "rounds": [
        {"round": 1, "receipt_hash": "one", "gain": False},
        {"round": 2, "receipt_hash": "two", "gain": False}], "no_gain_streak": 2}

    assert _record_optimizer_round(state, {"round": 3, "receipt_hash": "three", "gain": True})
    assert state["round"] == 3
    assert state["no_gain_streak"] == 0


def test_search_gain_requires_one_percent_confidence_and_no_workload_regression():
    manifest = {"schema_version": 1, "workloads": [
        {"id": "primary", "module": "demo", "function": "value", "role": "primary",
         "args": [], "kwargs": {}},
        {"id": "fallback", "module": "demo", "function": "value", "role": "regression",
         "args": [], "kwargs": {}}]}

    def evidence(primary, fallback):
        return {"workloads": manifest, "results": [
            {"id": "primary", "samples_ns": primary, "peak_rss_bytes": 1000,
             "peak_rss_samples": [1000] * len(primary)},
            {"id": "fallback", "samples_ns": fallback, "peak_rss_bytes": 1000,
             "peak_rss_samples": [1000] * len(fallback)}]}

    pristine = evidence([100_000_000] * 9, [100_000_000] * 9)
    supported = paired_compare(pristine,
        evidence([98_000_000] * 9, [100_000_000] * 9), minimum_improvement=.01)
    below_one_percent = paired_compare(pristine,
        evidence([99_500_000] * 9, [100_000_000] * 9), minimum_improvement=.01)
    inconclusive = paired_compare(pristine,
        evidence([90_000_000, 110_000_000] * 4 + [100_000_000], [100_000_000] * 9),
        minimum_improvement=.01)
    regression = paired_compare(pristine,
        evidence([98_000_000] * 9, [106_000_000] * 9), minimum_improvement=.01)

    assert supported["passed"]
    assert not below_one_percent["passed"]
    assert not inconclusive["passed"]
    assert regression["regressions"] == ["fallback"]


def test_fast_fallback_workload_calibrates_above_noise_floor(tmp_path, monkeypatch):
    module = ModuleType("fast_fallback_project")

    def reject(value):
        # Keep this rejection path short while leaving enough work that the
        # bounded timing batch can reliably reach the measurement floor.
        for marker in b"unsupported" * 32:
            value = marker ^ 17
        raise TypeError("unsupported")

    module.reject = reject
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.delenv("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME", raising=False)
    manifest = tmp_path / "fast-fallback-workload.json"
    manifest.write_text(json.dumps({"schema_version": 1, "workloads": [{
        "id": "invalid", "module": module.__name__, "function": "reject",
        "role": "regression", "args": [None], "kwargs": {},
        "native_required": False, "native_calls_per_call": 0}]}))

    record = run_manifest(manifest)["results"][0]

    assert record["timing_batch_size"] > 512
    assert record["timing_calibration_seconds"] >= MIN_TIMING_CALIBRATION_SECONDS
    assert record["timing_target_met"]


def test_benchmark_honors_configured_batch_duration(tmp_path, monkeypatch):
    module = ModuleType("configured_batch_project")
    module.value = lambda: 7
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.delenv("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME", raising=False)
    manifest = tmp_path / "workloads.json"
    manifest.write_text(json.dumps({"schema_version": 1, "workloads": [{
        "id": "api", "module": module.__name__, "function": "value", "role": "primary",
        "args": [], "kwargs": {}, "native_required": False, "native_calls_per_call": 0}]}))
    record = run_manifest(manifest, mode="search", minimum_batch_seconds=.001)["results"][0]
    assert record["minimum_batch_seconds"] == .001
    assert record["timing_calibration_seconds"] >= .001
    assert record["timing_target_met"]
    assert len(record["samples_ns"]) == PROJECT_SEARCH_TIMING_BATCHES


def test_operations_benchmark_does_not_resolve_scenario_as_module_function(tmp_path, monkeypatch):
    module = ModuleType("fake_construct_scenario")

    class Parser:
        def parse(self, payload):
            return [int.from_bytes(payload[offset:offset + 4], "little")
                    for offset in range(0, len(payload), 4)]

    module.Array = lambda count, _fmt: Parser()
    module.Int32ul = object()
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.delenv("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME", raising=False)
    payload = base64.b64encode(b"\x01\0\0\0\x02\0\0\0\x03\0\0\0\x04\0\0\0").decode()
    manifest = tmp_path / "operations-workload.json"
    manifest.write_text(json.dumps({"schema_version": 1, "workloads": [{
        "id": "public-array-parse", "module": module.__name__, "function": "parse",
        "role": "primary", "args": [], "kwargs": {}, "native_required": False,
        "native_calls_per_call": 0,
        "scenario": {"kind": "operations", "setup": [
            {"assign": "parser", "value": {"call": {"api": {
                "module": module.__name__, "name": "Array"}}, "args": [
                    {"literal": 4}, {"api": {"module": module.__name__, "name": "Int32ul"}}],
                "kwargs": {}}},
            {"assign": "payload", "value": {"literal": {
                "$portlab": "bytes", "base64": payload}}}],
            "run": [{"capture": {"call": {"attribute": {"ref": "parser"},
                                               "name": "parse"},
                                    "args": [{"ref": "payload"}], "kwargs": {}}}]}}]}))

    record = run_manifest(manifest, mode="search", minimum_batch_seconds=.001)["results"][0]
    assert record["result"] == {"status": "return", "value": snapshot([[1, 2, 3, 4]])}
    assert len(record["samples_ns"]) == PROJECT_SEARCH_TIMING_BATCHES

    count_output = tmp_path / "discovery-counts.json"
    run_discovery_sample(manifest, seconds=.5, count_output=count_output)
    assert json.loads(count_output.read_text())["api_invocations"]["public-array-parse"] > 0


@pytest.mark.parametrize("duration", [0, -1, True, float("nan"), float("inf"), 6])
def test_benchmark_rejects_invalid_batch_duration(tmp_path, duration):
    with pytest.raises(ValueError, match="minimum timing batch"):
        run_manifest(tmp_path / "unused.json", minimum_batch_seconds=duration)


def test_long_input_workload_calibrates_within_bounded_state_memory(tmp_path, monkeypatch):
    module = ModuleType("long_input_project")

    def consume(value):
        total = 0
        for character in value[:1024]:
            total += ord(character)
        return total

    module.consume = consume
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.delenv("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME", raising=False)
    text = "CamelCaseWorkload" * 1340
    manifest = tmp_path / "long-input-workload.json"
    manifest.write_text(json.dumps({"schema_version": 1, "workloads": [{
        "id": "long", "module": module.__name__, "function": "consume",
        "role": "regression", "args": [text], "kwargs": {},
        "native_required": False, "native_calls_per_call": 0}]}))

    record = run_manifest(manifest)["results"][0]

    serialized_size = len(json.dumps({"args": [text], "kwargs": {}},
                                     separators=(",", ":")).encode("utf-8"))
    assert len(text) > 20_000
    assert record["timing_batch_size"] <= MAX_TIMING_BATCH_INPUT_BYTES // serialized_size
    assert 1 < record["timing_batch_size"] <= MAX_TIMING_BATCH_CALLS
    assert record["timing_calibration_seconds"] >= MIN_TIMING_CALIBRATION_SECONDS
    assert record["timing_target_met"]


def test_benchmark_profile_attributes_one_public_call_to_installed_source(tmp_path, monkeypatch):
    source = tmp_path / "demo.py"
    source.write_text("def parse(count):\n    total = 0\n    for value in range(count):\n        total += value\n    return total\n")
    module = ModuleType("profiled_demo")
    exec(compile(source.read_text(), str(source), "exec"), module.__dict__)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.delenv("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME", raising=False)
    manifest = tmp_path / "profile-workload.json"
    manifest.write_text(json.dumps({"schema_version": 1, "workloads": [{
        "id": "large", "module": module.__name__, "function": "parse",
        "role": "primary", "args": [100], "kwargs": {}}]}))

    record = run_manifest(manifest, profile=True, source_root=tmp_path)["results"][0]

    assert record["profile"]["profiled_wall_seconds"] > 0
    row = next(item for item in record["profile"]["hotspots"] if item["function"] == "parse")
    assert row["path"] == "demo.py"
    assert row["calls"] == 1
    assert row["self_seconds"] > 0


def test_profile_call_does_not_include_source_mapping_time(tmp_path, monkeypatch):
    source = tmp_path / "slow_mapping.py"
    source.write_text("def parse():\n    return 1\n")
    module = ModuleType("slow_mapping_demo")
    exec(compile(source.read_text(), str(source), "exec"), module.__dict__)

    clock = SimpleNamespace(value=0.0)
    original_read_text = Path.read_text

    def controlled_clock():
        return clock.value

    def slow_source_mapping(path, *args, **kwargs):
        if path == source:
            clock.value += 10.0
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(project_benchmark.time, "perf_counter", controlled_clock)
    monkeypatch.setattr(Path, "read_text", slow_source_mapping)

    profile = profile_call(module.parse, [], {}, tmp_path)

    assert profile["profiled_wall_seconds"] == 0.0


def test_workload_exception_oracle_includes_structured_position_attributes():
    module = ModuleType("structured_error_project")

    class ParseError(ValueError):
        def __init__(self, position):
            self.pos = position
            super().__init__("invalid input")

    module.fail = lambda position: (_ for _ in ()).throw(ParseError(position))
    reference = outcome(module.fail, [4], {}, [])
    candidate = outcome(module.fail, [5], {}, [])

    assert reference["status"] == "exception"
    assert reference["message"] == candidate["message"]
    assert reference["attributes"]["pos"] == 4
    assert reference != candidate


def test_benchmark_ignores_python_fallback_native_counter(tmp_path, monkeypatch):
    calls = SimpleNamespace(value=0)
    module = ModuleType("fake_python_fallback_project")
    module._native = SimpleNamespace(fast_call_count=lambda: calls.value)
    module.value = lambda: 7
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.delenv("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME", raising=False)
    manifest = tmp_path / "fallback-observer-workload.json"
    manifest.write_text(json.dumps({"schema_version": 1, "workloads": [{
        "id": "api", "module": module.__name__, "function": "value",
        "role": "primary", "args": [], "kwargs": {}, "native_required": False,
        "native_calls_per_call": 0}]}))
    record = run_manifest(manifest)["results"][0]
    assert record["native_timed_calls"]["delta"] == 0
    assert record["native_timed_calls"]["expected"] == 0
    assert record["native_timed_calls"]["candidate_expected"] == 0
    assert record["native_timed_calls"]["delta"] == 0
    assert record["route_observation"]["candidate_extension_entries"] == 0


def test_benchmark_snapshots_nested_bytearray_results(tmp_path, monkeypatch):
    module = ModuleType("fake_segno_project")
    Code = __import__("collections").namedtuple("Code", "matrix version")
    module.make = lambda: Code((bytearray([0, 1, 0]), bytearray([1, 0, 1])), 1)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    manifest = tmp_path / "bytearray-workload.json"
    manifest.write_text(json.dumps({"schema_version": 1, "workloads": [{
        "id": "matrix", "module": module.__name__, "function": "make",
        "role": "primary", "args": [], "kwargs": {}}]}))

    result = run_manifest(manifest)["results"][0]["result"]
    assert result["status"] == "return"
    matrix = result["value"]["value"][0]["value"]
    assert matrix == [
        {"type": "builtins.bytearray", "value": "AAEA"},
        {"type": "builtins.bytearray", "value": "AQAB"},
    ]
    assert snapshot(bytearray([0, 255])) == {"type": "builtins.bytearray", "value": "AP8="}


def test_native_observer_finds_a_configured_top_level_extension(tmp_path, monkeypatch):
    observation = ModuleType("demo")
    extension_name = "_demo_portlab_native"
    extension = ModuleType(extension_name)
    extension.__file__ = str(tmp_path / (extension_name + sysconfig.get_config_var("EXT_SUFFIX")))
    monkeypatch.setitem(sys.modules, extension_name, extension)
    monkeypatch.setenv("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME", extension_name)
    assert native_extension_names(observation) == {extension_name}


def test_native_observer_ignores_existing_project_extensions(tmp_path, monkeypatch):
    observation = ModuleType("demo")
    unrelated_name = "demo._existing_native"
    unrelated = ModuleType(unrelated_name)
    unrelated.__file__ = str(tmp_path / ("_existing_native" + sysconfig.get_config_var("EXT_SUFFIX")))
    monkeypatch.setitem(sys.modules, unrelated_name, unrelated)
    monkeypatch.setenv("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME", "demo._portlab_native")

    assert native_extension_names(observation) == set()


def test_workloads_support_bytes_tuple_projection_and_multi_call_provenance():
    manifest = {"schema_version": 1, "workloads": [{"id": "encoded", "module": "demo",
        "function": "value", "role": "primary", "args": [{"$portlab": "tuple", "items": [
            {"$portlab": "bytes", "base64": "YQ=="}]}], "kwargs": {},
        "native_observation_module": "demo.native.deep", "native_calls_per_call": 2,
        "native_required": True, "projection": [{"index": 0}]}]}
    value = validate_workloads(manifest)
    assert value["workloads"][0]["native_calls_per_call"] == 2
    assert value["workloads"][0]["case"] == "valid"
    fallback_manifest = {"schema_version": 1, "workloads": [{
        "id": "valid", "module": "demo", "function": "value", "role": "primary",
        "args": [], "kwargs": {}}, {"id": "fallback", "module": "demo", "function": "value",
        "role": "regression", "args": [], "kwargs": {}, "native_calls_per_call": 0,
        "native_required": False, "case": "fallback"}]}
    fallback = validate_workloads(fallback_manifest)
    assert fallback["workloads"][1]["case"] == "fallback"
    with pytest.raises(ValueError, match="fallback workloads"):
        validate_workloads({"schema_version": 1, "workloads": [{**fallback["workloads"][1],
            "native_required": True}]})
    with pytest.raises(ValueError, match="projection"):
        validate_workloads({"schema_version": 1, "workloads": [{**manifest["workloads"][0],
            "projection": [{"call": "unsupported"}]}]})


def test_safe_wheel_installer_checks_record_layout_and_interpreter(tmp_path):
    from packaging.tags import sys_tags
    tag = str(next(iter(sys_tags())))
    wheel = tmp_path / f"demo-1.0-{tag}.whl"
    adapter = {"package": "demo", "module_file": None,
               "extension_import_name": "demo._portlab_native",
               "distribution": {"name": "demo", "version": "1.0"}}
    suffix = sysconfig.get_config_var("EXT_SUFFIX")
    entries = {
        "demo/__init__.py": b"value = 1\n",
        f"demo/_portlab_native{suffix}": b"fake native extension",
        "demo-1.0.dist-info/METADATA": b"Metadata-Version: 2.1\nName: demo\nVersion: 1.0\n",
        "demo-1.0.dist-info/WHEEL": f"Wheel-Version: 1.0\nTag: {tag}\n".encode(),
    }
    record = io.StringIO()
    writer = csv.writer(record, lineterminator="\n")
    for name, content in entries.items():
        digest = "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode().rstrip("=")
        writer.writerow((name, digest, len(content)))
    writer.writerow(("demo-1.0.dist-info/RECORD", "", ""))
    entries["demo-1.0.dist-info/RECORD"] = record.getvalue().encode()
    import zipfile
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    site = tmp_path / "site"
    result = install_wheel(wheel, site, adapter)
    assert result["installer"] == "portlab-wheel-installer-v1"
    assert (site / "demo/__init__.py").is_file()
    assert (site / f"demo/_portlab_native{suffix}").is_file()


def test_performance_miss_reprofile_and_terminal_state():
    from harness.project_benchmark import snapshot
    from harness.project_run_state import _exhausted_performance_state, _function_reprofile
    table = _function_reprofile(
        [{"function": "Lexer.get_tokens", "self_seconds": 1.0}, {"function": "other", "self_seconds": 0.2}],
        [{"function": "Lexer.get_tokens", "self_seconds": 1.4}])
    assert table[0]["function"] == "Lexer.get_tokens"
    assert table[0]["before_self_seconds"] == 1.0
    assert table[0]["after_self_seconds"] == 1.4
    assert _exhausted_performance_state(True) == "performance_failed"
    assert _exhausted_performance_state(False) == "final_performance_confirmation_failed"
    with pytest.raises(TypeError, match="consume_result true"):
        snapshot((item for item in [1]))
    with pytest.raises(ValueError, match=r'\[\{"index": 0\}\]'):
        validate_workloads({"schema_version": 1, "workloads": [{
            "id": "primary", "module": "pkg", "function": "parse", "role": "primary",
            "args": [], "kwargs": {}, "projection": ["[0]"]}]})
