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

from harness.project_analysis import (ProjectProfiler, paired_compare, rank_hotspots,
                                      workload_profile_opportunities,
                                      validate_workloads, workload_hash, research_profile)
from harness.config import load_config
from harness.projects import (approve_project_guide, configure_project, load_project,
                              prepare_project, live_preflight_project, ProjectSpec,
                              _configuration_hash, _publish_configuration)
from harness.git import Git
from harness.project_workflow import (_implementation_review_session, _prepare_writer_task,
                                      _pristine_review_source, _research_recovery_prompt,
                                      _research_revision_prompt,
                                      _review_workload_manifest,
                                      _controller_acceptance_contract,
                                      _effective_workload_manifest, _research_plan_binding_matches,
                                      _candidate_output_fingerprint, _remove_researcher_workloads,
                                      _native_execution_contract, _native_call_diagnostics,
                                      _performance_recovery_summary,
                                      _validate_plan_workload_estimates,
                                      _import_verification_error, _canonicalize_candidate_helper_calls)
from harness.project_benchmark import native_extension_names, outcome, run_manifest, snapshot
from harness.project_package import install_wheel, merge_native_wheel
from harness.project_build import BuildBlocker, locked_wheels
from harness.project_adapter import infer_adapter, project_contract, validate_adapter
from harness.project_workflow import ProjectChecks
from harness import project_workflow
from harness.project_workflow import create_project_run, execute_project_run, profile_project
from harness.sandbox import MacSandbox
from harness.project_workflow import baseline_project
from harness.runtime import ROOT
from harness.llm import FakeClient, fake_response


def test_writer_scope_uses_profile_relative_source_paths(tmp_path):
    root = tmp_path / "project"
    source = root / "reference/src/demo/parser.py"
    source.parent.mkdir(parents=True)
    source.write_text("def parse_value(text):\n    return text\n")
    spec = SimpleNamespace(root=root, reference="reference", candidate="candidate",
                           import_root="src", adapter={"package": "demo", "modules": ["demo"]},
                           tests=[])
    profile = {"hotspots": [{"path": "src/demo/parser.py", "function": "parse_value", "line": 1}]}
    opportunity = {"file": "src/demo/parser.py", "function": "parse_value", "line": 1}

    scope = project_workflow._validated_writer_scope(spec, opportunity, profile)

    assert scope.source_target == "reference/src/demo/parser.py"
    assert "reference/src/demo/parser.py" in scope.readable
    assert "candidate/src/demo/parser.py" in scope.writable


def test_configured_workload_manifest_overrides_researcher_suggestions(tmp_path):
    manifest = {"schema_version": 1, "workloads": [{
        "id": "pinned-case", "module": "demo", "function": "work", "role": "primary",
        "args": [1], "kwargs": {}, "native_observation_module": "demo",
        "native_calls_per_call": 1, "native_required": True, "projection": [], "case": "valid"}]}
    (tmp_path / "workloads.json").write_text(json.dumps(manifest))
    spec = SimpleNamespace(root=tmp_path, workload="workloads.json")
    plan = {"workloads": [{**manifest["workloads"][0], "args": [2]}]}

    assert _effective_workload_manifest(spec, plan) == manifest


def test_researcher_cannot_author_configured_workload_cases():
    spec = SimpleNamespace(workload="runs/controller/workloads/pinned.json")
    plan = {"summary": "analysis", "workloads": [{"id": "model-authored"}], "opportunities": []}

    sanitized, changed = _remove_researcher_workloads(spec, plan)

    assert changed
    assert "workloads" not in sanitized
    assert "workloads" in plan


def test_native_execution_contract_preserves_per_workload_counts():
    manifest = {"workloads": [
        {"id": "single", "case": "valid", "native_required": True,
         "native_calls_per_call": 1},
        {"id": "array", "case": "valid", "native_required": True,
         "native_calls_per_call": 1001},
        {"id": "fallback", "case": "fallback", "native_required": False,
         "native_calls_per_call": 0},
    ]}

    contract = _native_execution_contract(manifest)

    assert [row["expected_calls_across_timed_samples"] for row in contract] == [9, 9009, 0]
    assert [row["native_required"] for row in contract] == [True, True, False]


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
         "observed_calls_across_nine_invocations": 18,
         "observed_calls_per_invocation": 2, "timed_invocations": 9,
         "controller_required_total": 27, "reported_expected_total": 27},
        {"workload_id": "unterminated", "timed_repetition": 1,
         "required_calls_per_public_invocation": 0,
         "observed_calls_across_nine_invocations": 9,
         "observed_calls_per_invocation": 1, "timed_invocations": 9,
         "controller_required_total": 0, "reported_expected_total": 0},
    ]


def test_writer_recovery_receives_failed_commands_without_unbounded_read_history():
    from harness.project_workflow import _writer_recovery_receipts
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
    from harness.project_workflow import _writer_recovery_constraints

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
    from harness.project_workflow import _writer_recovery_constraints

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
        "speedup_ci95": [.64, .93], "regression_supported": True}]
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


def test_candidate_fingerprint_accepts_single_module_layout(tmp_path):
    task = tmp_path / "task"
    (task / "candidate").mkdir(parents=True)
    (task / "candidate/demo.py").write_text("def value(): return 1\n")
    (task / "project.json").write_text(json.dumps({"contract": {
        "imports": {"root": ".", "source_files": ["demo.py"]},
        "worker": {"source_roots": ["demo"], "native_outputs": []}}}))

    digest = _candidate_output_fingerprint(task)

    assert isinstance(digest, str)
    assert len(digest) == 64


def test_import_verification_error_preserves_isolated_interpreter_output():
    error = _import_verification_error(SimpleNamespace(
        returncode=1, timed_out=False, output="Traceback (most recent call last):\nImportError: bad ABI\n"))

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
               "installation": {"site_sha256": project_workflow.installed_site_hash(site)}}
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

    result = checks.run("mapped_tests")

    assert result["returncode"] == 125
    assert "rebuild the wheel" in result["output"]


def test_writer_scope_accepts_legacy_reference_prefixed_paths(tmp_path):
    root = tmp_path / "project"
    source = root / "reference/src/demo/parser.py"
    source.parent.mkdir(parents=True)
    source.write_text("def parse_value(text):\n    return text\n")
    spec = SimpleNamespace(root=root, reference="reference", candidate="candidate",
                           import_root="src", adapter={"package": "demo", "modules": ["demo"]},
                           tests=[])
    profile = {"hotspots": [{"path": "src/demo/parser.py", "function": "parse_value", "line": 1}]}
    opportunity = {"file": "reference/src/demo/parser.py", "function": "parse_value", "line": 1}

    scope = project_workflow._validated_writer_scope(spec, opportunity, profile)

    assert scope.source_target == "reference/src/demo/parser.py"
    assert "reference/src/demo/parser.py" in scope.readable
from harness.store import Store
from harness.tools import Registry
from harness.sandbox import Jail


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


def test_research_recovery_includes_receipts_from_truncated_response():
    spec = SimpleNamespace(metadata=lambda: {"id": "sample"}, reference="reference")
    events = [
        {"kind": "response_limit", "payload": {"session": "researcher-0"}},
        {"kind": "tool_result", "payload": {"session": "researcher-0", "id": "tool-1",
            "receipt": {"is_error": True, "value": {"error": "output_limit"}}}},
    ]

    prompt = json.loads(_research_recovery_prompt(spec, {"hotspots": []}, events))

    assert prompt["completed_tool_receipts"] == [{"id": "tool-1", "is_error": True,
        "value": {"error": "output_limit"}}]


def test_research_revision_prompt_carries_review_findings_and_pinned_cases(tmp_path):
    workloads = {"schema_version": 1, "workloads": [
        {"id": "primary-case", "module": "samplelib", "function": "parse",
         "role": "primary", "args": ["key=1"], "kwargs": {},
         "native_observation_module": "samplelib", "native_calls_per_call": 1,
         "native_required": True, "projection": [], "case": "valid"},
        {"id": "fallback-case", "module": "samplelib", "function": "parse",
         "role": "regression", "args": [chr(0xD800)], "kwargs": {},
         "native_observation_module": "samplelib", "native_calls_per_call": 0,
         "native_required": False, "projection": [], "case": "fallback"}]}
    (tmp_path / "workloads.json").write_text(json.dumps(workloads))
    spec = SimpleNamespace(id="fixture", root=tmp_path, workload="workloads.json",
                           metadata=lambda: {"id": "fixture", "package": "samplelib"})
    review = {"verdict": "changes_required", "issues": [{
        "severity": "high", "location": "workload_ids",
        "description": "Include fallback cases in the regression set."}]}

    prompt = json.loads(_research_revision_prompt(spec,
        {"opportunities": [{"id": "parse-kernel"}]}, review,
        {"source_hash": "pinned-source", "hotspots": []}))

    assert prompt["independent_review"] == review
    assert prompt["immutable_workload_observations"] == [
        {"id": "primary-case", "case": "valid", "native_required": True,
         "candidate_calls_per_invocation": 1},
        {"id": "fallback-case", "case": "fallback", "native_required": False,
         "candidate_calls_per_invocation": 0}]
    assert prompt["controller_pinned_workloads"]["workloads"][1]["args"][0]["last_text_repr"] == repr(chr(0xD800))
    assert prompt["controller_pinned_workloads"]["workloads"][1]["args"][0]["sha256_utf8_surrogatepass"]
    surrogate_facts = prompt["controller_pinned_workloads"]["workloads"][1]["args"][0]
    assert surrogate_facts["utf8_surrogatepass_bytes"] == len(chr(0xD800).encode("utf-8", "surrogatepass"))
    assert surrogate_facts["lone_surrogate_positions"] == [0]
    assert any("sole performance acceptance witness" in item
               for item in prompt["required_revisions"])
    assert any("complete frozen workload set" in item
               for item in prompt["required_revisions"])
    assert any("every helper entry" in item for item in prompt["required_revisions"])
    assert any("do not calculate or duplicate per-entry character spans" in item
               for item in prompt["required_revisions"])
    assert any("zero expected helper count means no helper entry" in item
               for item in prompt["required_revisions"])
    assert any("structured workload_audit" in item for item in prompt["required_revisions"])
    assert "tomli" not in json.dumps(prompt).lower()


def test_controller_binds_research_call_counts_to_pinned_workloads():
    plan = {"opportunities": [{"candidate_helper_calls_per_public_call": {
        "primary": 99, "invalid": 1}}]}
    manifest = {"workloads": [
        {"id": "primary", "native_required": True, "native_calls_per_call": 2},
        {"id": "invalid", "native_required": False, "native_calls_per_call": 0}]}

    bound, adjustments = _canonicalize_candidate_helper_calls(plan, manifest)

    assert bound["opportunities"][0]["candidate_helper_calls_per_public_call"] == {
        "primary": 2, "invalid": 0}
    assert adjustments == [{"opportunity_index": 0,
        "proposed": {"primary": 99, "invalid": 1},
        "controller_contract": {"primary": 2, "invalid": 0}}]


def test_planner_reuses_declared_workloads_and_maps_source_paths(tmp_path):
    (tmp_path / "reference/src/pkg").mkdir(parents=True)
    (tmp_path / "reference/src/pkg/module.py").write_text("def parse(): pass\n")
    declared = {"schema_version": 1, "workloads": [{"id": "known", "module": "pkg",
        "function": "parse", "role": "primary", "args": [], "kwargs": {}}]}
    registry = Registry(Jail(tmp_path, ["reference"], []), None, None, planner=True,
                        planner_workloads=declared)
    arguments = {"summary": "profiled parser", "opportunities": [{"id": "parse", "module": "pkg",
        "function": "parse", "file": "src/pkg/module.py", "line": 1, "reason": "hotspot",
        "workload_ids": ["generated-id"], "candidate_helper_calls_per_public_call": {"known": 1},
        "workload_audit": [{"workload_id": "known", "source_path": "src/pkg/module.py",
            "helper_entry_expectation": "one entry", "fallback_behavior": "none for this workload",
            "role": "primary"}], "span_audit": [],
        "estimated_runtime_return": 0.1,
        "string_index_policy": "not_applicable",
        "estimated_memory_return": 0.0, "eligible_inputs": "valid strings",
        "fallback": "use Python"}], "stop_reason": ""}

    result = asyncio.run(registry.execute("submit_plan", arguments))

    assert "workloads" not in registry.definitions()[-1]["input_schema"]["properties"]
    assert result["workloads"] == [{"id": "known", "module": "pkg", "function": "parse",
        "role": "primary", "args": [], "kwargs": {}, "native_observation_module": "pkg",
        "native_calls_per_call": 1, "native_required": True, "projection": [], "case": "valid"}]
    assert result["opportunities"][0]["file"] == "reference/src/pkg/module.py"
    assert result["opportunities"][0]["workload_ids"] == ["known"]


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

    monkeypatch.setattr(project_workflow, "sandbox_for", fake_sandbox_for)
    monkeypatch.setattr(project_workflow, "run_project_tests", fake_project_tests)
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
    assert observed["timeout"] == 30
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
    monkeypatch.setattr("harness.project_build.build_source_wheel",
                        lambda *args, **kwargs: tmp_path / "reference.whl")
    calls = []

    def run_tests(*args, profile=False, **kwargs):
        calls.append(profile)
        if not profile:
            return {"passed": True, "pytest_exit": 0, "count": 10, "executed": 10,
                    "output": "10 passed"}
        return {"passed": False, "pytest_exit": 1, "returncode": 1, "count": 10,
                "executed": 10, "output": "profile overhead exceeded timing assertion",
                "hotspots": [{"path": "demo.py", "function": "value", "line": 1}],
                "allocation_sites": []}

    monkeypatch.setattr("harness.project_tests.run_project_tests", run_tests)
    report = profiler._run("reference")

    assert calls == [False, True]
    assert report["passed"] is True
    assert report["pytest_exit"] == 0
    assert report["profiled_test_run_passed"] is False
    assert report["profiled_test_run_exit"] == 1
    assert report["hotspots"][0]["function"] == "value"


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


@pytest.mark.skipif(platform.system() != "Darwin", reason="the project adapter builds in the macOS sandbox")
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
    sandbox = MacSandbox(task, [task / "candidate", ROOT / ".toolchain", ROOT / ".venv"], [], scratch)
    sandbox.preflight()
    monkeypatch.setattr(project_workflow, "locked_wheels", lambda *args, **kwargs: [])
    monkeypatch.setattr(project_workflow, "build_source_wheel",
                        lambda task, contract, artifacts, sandbox, **kwargs:
                            _fake_project_wheel(task, sandbox.scratch, "candidate"))
    monkeypatch.setattr(project_workflow, "run_project_tests",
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


@pytest.mark.skipif(platform.system() != "Darwin", reason="the complete project workflow uses the macOS sandbox")
@pytest.mark.parametrize("layout", ["flat-package", "src-package", "single-module"])
def test_fake_client_project_workflow_accepts_each_supported_layout(tmp_path, layout, monkeypatch):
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
    monkeypatch.setattr(project_workflow, "locked_wheels", lambda *args, **kwargs: [])
    monkeypatch.setattr(project_workflow, "build_source_wheel",
                        lambda task, contract, artifacts, sandbox, **kwargs:
                            _fake_project_wheel(task, sandbox.scratch, "candidate"))
    monkeypatch.setattr(project_workflow, "run_project_tests",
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
        installation = project_workflow.install_public_wheel(wheel, site, python=ROOT / ".venv/bin/python", sandbox=sandbox)
        result = {"passed": True, "reference_wheel": {"path": str(wheel),
            "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(), "installation": installation}}
        payload = {"project_id": spec.id, "source_hash": spec.source_hash,
            "configuration_hash": spec.configuration_hash, "environment_lock_hash": spec.environment_lock["sha256"],
            "result": result}
        (project_root / "runs/bundle/project-baseline.json").write_text(json.dumps(payload))
        return payload
    monkeypatch.setattr(project_workflow, "baseline_project", fake_reference_baseline)
    def fake_execute_workloads(spec, manifest, tree="reference", *, samples=9,
                               package_root_override=None, profile=False):
        rows = []
        source_path = (spec.adapter.get("module_file") or
            (Path(spec.import_root) / spec.package / "__init__.py").as_posix())
        for item in manifest["workloads"]:
            candidate_native_calls = (9 * item.get("native_calls_per_call", 1)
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
                "native_timed_calls": [{"delta": candidate_native_calls,
                    "expected": candidate_native_calls,
                    "candidate_expected": 9 * item.get("native_calls_per_call", 1),
                    "candidate_calls_per_invocation": item.get("native_calls_per_call", 1)
                        if item.get("native_required") else 0,
                    "extension_loaded": tree == "candidate"}] * samples,
                **({"profile": measured_profile} if profile else {})})
        return {"results": rows, "workloads": manifest,
                "workload_hash": workload_hash(manifest)}
    monkeypatch.setattr(project_workflow, "execute_workloads", fake_execute_workloads)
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
        compact = project_workflow.make_research_profile(spec, reference)
        report = {"project_id": spec.id, "source_hash": spec.source_hash,
                  "configuration_hash": spec.configuration_hash, "reference": reference,
                  "inventory": {"opportunities": compact["hotspots"],
                      "allocation_sites": compact["allocation_sites"], "stop": compact["stop"],
                      "reason": compact["stop_reason"],
                      "best_suite_profile_hint": compact["best_suite_profile_hint"]},
                  "test_dependencies": None}
        project_workflow.dump(project_workflow._evidence_root(spec) / "reference-profile.json", report)
        project_workflow.dump(project_workflow._evidence_root(spec) / "research-profile.json", compact)
        return {"passed": True, "pytest_exit": 0, "source_hash": spec.source_hash,
                "hotspots": compact["hotspot_count"],
                "allocation_sites": compact["allocation_site_count"], "stop": compact["stop"],
                "reason": compact["stop_reason"], "evidence": "runs/bundle/reference-profile.json"}
    monkeypatch.setattr(project_workflow, "profile_project", fake_project_profile)
    approve_project_guide(spec.id, "fixture reviewer", controller)
    config = copy.deepcopy(load_config())
    config["limits"].update(max_turns=300, max_tokens=50_000_000, max_cost_usd=100.0,
                            max_output_tokens=8192, command_timeout=300)
    profile_status = project_workflow.profile_project(spec, config)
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
    plan = {"summary": "Port the profiled value kernel.", "workloads": workloads,
        "opportunities": [{"id": "value-kernel", "module": module, "function": "value",
            "file": "reference/" + hotspot["path"], "line": hotspot["line"],
            "reason": "Profiled Python loop workload. valid is the performance witness; boundary, invalid, and fallback are checked for the Python path and regression behavior.",
            "workload_ids": ["valid", "boundary", "invalid", "fallback"],
            "candidate_helper_calls_per_public_call": {"valid": 1, "boundary": 0, "invalid": 0, "fallback": 0},
            "workload_audit": [
                {"workload_id": "valid", "source_path": hotspot["path"],
                 "helper_entry_expectation": "one entry", "fallback_behavior": "native path", "role": "primary"},
                {"workload_id": "boundary", "source_path": hotspot["path"],
                 "helper_entry_expectation": "zero entries", "fallback_behavior": "Python path", "role": "regression"},
                {"workload_id": "invalid", "source_path": hotspot["path"],
                 "helper_entry_expectation": "zero entries", "fallback_behavior": "Python path", "role": "regression"},
                {"workload_id": "fallback", "source_path": hotspot["path"],
                 "helper_entry_expectation": "zero entries", "fallback_behavior": "Python path", "role": "regression"}],
            "span_audit": [],
            "estimated_runtime_return": 0.05, "estimated_memory_return": 0.0,
            "string_index_policy": "not_applicable",
            "eligible_inputs": "Integers greater than one.",
            "fallback": "Keep zero, one, negative, and extension-unavailable inputs on Python."}],
        "stop_reason": ""}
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
            "deviations": [], "blockers": [], "notes": "Fixture worker completed the declared kernel."}
    approve = {"verdict": "approve", "issues": []}
    client = FakeClient([
        fake_response(("plan", "submit_plan", plan)),
        fake_response(("research-review", "submit_review", approve)),
        fake_response(("rust", "write_file", {"path": "candidate/native/src/lib.rs", "content": rust}),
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
        fake_response(("implementation-review", "submit_review", approve)),
    ])
    store = Store(tmp_path / "state")
    try:
        run_id = create_project_run(spec, store)
        result = asyncio.run(execute_project_run(spec, run_id, client, store, config))
        assert result["state"] == "accepted", result
        assert result["performance"]["passed"]
        assert result["speedup_summary"] == result["performance"]["speedup_summary"]
        assert result["speedup_summary"]["overall"]["workload_ids"] == ["boundary", "fallback", "invalid", "valid"]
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
        assert len(client.requests) == 5
        research_review_prompt = json.loads(client.requests[1]["messages"][0]["content"])
        assert research_review_prompt["plan"]["controller_acceptance"]["python_string_offset_contract"]
        assert "withdraw that issue" in research_review_prompt["review_instructions"]
        review_prompt = json.loads(client.requests[-1]["messages"][0]["content"])
        assert "def value(n):" in review_prompt["pristine_reference_source"]
        assert "comparing the final diff against the supplied pristine reference source" in review_prompt["review_instructions"]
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
    with pytest.raises(ValueError, match="at least one public-API workload"):
        validate_workloads({"schema_version": 1, "workloads": []})


def test_rank_hotspots_keeps_full_inventory_and_stops_below_five_percent():
    report = {"hotspots": [{"path": f"demo/{i}.py", "line": 1, "function": str(i),
                            "cumulative_seconds": 1} for i in range(10)], "allocation_sites": []}
    result = rank_hotspots(report)
    assert len(result["opportunities"]) == 10
    assert result["stop"]
    assert "end_to_end_return" not in result["opportunities"][0]


def test_workload_profile_opportunity_uses_same_case_wall_time_and_rejects_noisy_profiles():
    profile = {"hotspots": [{"path": "src/demo.py", "line": 4, "function": "parse"}]}
    attribution = {"results": [{"id": "large", "role": "primary",
        "samples_ns": [100_000_000] * 9, "profile": {"profiled_wall_seconds": .2,
                "profile_overhead_ratio": 2.0, "hotspots": [{"source_path": "src/demo.py",
                    "line": 4, "function": "parse", "self_seconds": .06}] }},
        {"id": "small", "role": "regression", "samples_ns": [10_000_000] * 9,
         "profile": {"profiled_wall_seconds": .2, "profile_overhead_ratio": 20.0,
             "hotspots": [{"source_path": "src/demo.py", "line": 4,
                           "function": "parse", "self_seconds": .05}]}}]}

    result = workload_profile_opportunities(profile, attribution)

    opportunity = result["opportunities"][0]
    assert opportunity["estimated_runtime_return"] == pytest.approx(.075)
    assert opportunity["workload_estimates"][0]["reliable"]
    assert opportunity["workload_estimates"][0]["unprofiled_median_wall_seconds"] == pytest.approx(.1)
    assert opportunity["workload_estimates"][0]["diagnostic_profiled_wall_seconds"] == pytest.approx(.2)
    assert opportunity["workload_estimates"][0]["overhead_adjusted_self_seconds"] == pytest.approx(.03)
    assert opportunity["workload_estimates"][0]["conservative_return_bound"] == pytest.approx(.075)
    assert not opportunity["workload_estimates"][1]["reliable"]
    assert result["estimate_semantics"].startswith("screening bounds use unprofiled medians")
    assert result["decision_state"] == "actionable-opportunity"


@pytest.mark.parametrize("unresolved_role", ["primary", "regression"])
def test_stop_requires_usable_evidence_for_every_primary_workload(unresolved_role):
    profile = {"hotspots": [{"path": "demo.py", "line": 1, "function": "value"}]}
    def measured_case(identifier, role, ratio):
        return {"id": identifier, "role": role, "samples_ns": [100_000_000] * 9,
                "profile": {"profile_overhead_ratio": ratio, "hotspots": [
                    {"source_path": "demo.py", "line": 1, "function": "value",
                     "self_seconds": .001}]}}
    attribution = {"results": [measured_case("measured", "primary", 1),
                                measured_case("unresolved", unresolved_role, 20)]}

    result = workload_profile_opportunities(profile, attribution)

    assert result["stop"] is (unresolved_role == "regression")
    assert result["decision_state"] == ("no-worthwhile-opportunity"
        if unresolved_role == "regression" else "insufficient-evidence")
    if unresolved_role == "primary":
        with pytest.raises(ValueError, match="insufficient to justify a stop"):
            _validate_plan_workload_estimates({"opportunities": [], "stop_reason": "nothing worthwhile"},
                {"workload_decision_state": result["decision_state"]})


def test_usable_regression_profile_cannot_substitute_for_primary_measurement():
    profile = {"hotspots": [{"path": "demo.py", "line": 1, "function": "value"}]}
    attribution = {"results": [
        {"id": "primary", "role": "primary", "samples_ns": [100_000_000] * 9,
         "profile": {"profile_overhead_ratio": 20, "hotspots": [
             {"source_path": "demo.py", "line": 1, "function": "value", "self_seconds": .001}]}},
        {"id": "regression", "role": "regression", "samples_ns": [100_000_000] * 9,
         "profile": {"profile_overhead_ratio": 1, "hotspots": [
             {"source_path": "demo.py", "line": 1, "function": "value", "self_seconds": .001}]}}]}

    result = workload_profile_opportunities(profile, attribution)

    assert not result["stop"]
    assert result["decision_state"] == "insufficient-evidence"


def test_plan_estimate_cannot_exceed_direct_workload_bound_or_claim_unmeasured_memory():
    profile = {"workload_opportunities": [{"path": "demo.py", "line": 4,
        "function": "parse", "workload_estimates": [
            {"workload_id": "large", "role": "primary", "reliable": True,
             "conservative_return_bound": .08},
            {"workload_id": "fallback", "role": "regression", "reliable": False,
             "conservative_return_bound": None}]}],
        "workload_attribution": {"results": [
            {"id": "large", "native_timed_calls": [{"candidate_calls_per_invocation": 1}]},
            {"id": "fallback", "native_timed_calls": [{"candidate_calls_per_invocation": 0}]}]}}
    plan = {"opportunities": [{"file": "demo.py", "line": 4, "function": "parse",
        "workload_ids": ["large", "fallback"], "candidate_helper_calls_per_public_call": {"large": 1, "fallback": 0},
        "workload_audit": [
            {"workload_id": "large", "source_path": "demo.py", "helper_entry_expectation": "one entry",
             "fallback_behavior": "native fast path", "role": "primary"},
            {"workload_id": "fallback", "source_path": "demo.py", "helper_entry_expectation": "zero entries",
             "fallback_behavior": "unchanged Python path", "role": "regression"}],
        "string_index_policy": "python_codepoint_indices",
        "estimated_runtime_return": .05,
        "estimated_memory_return": 0}]}
    assert _validate_plan_workload_estimates(plan, profile) == plan
    with pytest.raises(ValueError, match="below the guide's 5% minimum"):
        _validate_plan_workload_estimates({"opportunities": [{**plan["opportunities"][0],
            "estimated_runtime_return": .049}]}, profile)
    with pytest.raises(ValueError, match="every frozen workload"):
        _validate_plan_workload_estimates({"opportunities": [{**plan["opportunities"][0],
            "workload_ids": ["large"]}]}, profile)
    with pytest.raises(ValueError, match="structured workload audit must cover every frozen workload"):
        _validate_plan_workload_estimates({"opportunities": [{**plan["opportunities"][0],
            "workload_audit": plan["opportunities"][0]["workload_audit"][:1]}]}, profile)
    with pytest.raises(ValueError, match="native call counts do not match"):
        _validate_plan_workload_estimates({"opportunities": [{**plan["opportunities"][0],
            "candidate_helper_calls_per_public_call": {"large": 1, "fallback": 1}}]}, profile)
    with pytest.raises(ValueError, match="direct workload-profile bound"):
        _validate_plan_workload_estimates({"opportunities": [{**plan["opportunities"][0],
            "estimated_runtime_return": .1}]}, profile)
    with pytest.raises(ValueError, match="memory returns require direct workload-level"):
        _validate_plan_workload_estimates({"opportunities": [{**plan["opportunities"][0],
            "estimated_memory_return": .1}]}, profile)
    with pytest.raises(ValueError, match="declare how native string offsets"):
        _validate_plan_workload_estimates({"opportunities": [{key: value for key, value in
            plan["opportunities"][0].items() if key != "string_index_policy"}]}, profile)


def test_no_opportunity_plan_must_match_the_controller_stop_decision():
    profile = {"workload_decision_state": "no-worthwhile-opportunity",
        "workload_opportunities": [{"workload_estimates": [
            {"role": "primary", "reliable": True, "conservative_return_bound": .0179},
            {"role": "regression", "reliable": False, "conservative_return_bound": None}]}]}
    plan = {"opportunities": [],
            "stop_reason": "Controller state is no-worthwhile-opportunity; best reliable primary bound is 1.79%, below 5%."}
    assert _validate_plan_workload_estimates(plan, profile) == plan
    profile["workload_opportunities"][0]["workload_estimates"][0]["conservative_return_bound"] = .05
    with pytest.raises(ValueError, match="contradicts the controller's 5% workload decision"):
        _validate_plan_workload_estimates(plan, profile)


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


def test_paired_gate_does_not_call_uncertain_point_slowdown_a_supported_regression(monkeypatch):
    workloads = {"schema_version": 1, "workloads": [{"id": "small", "module": "demo",
        "function": "value", "role": "primary", "args": [], "kwargs": {}}]}
    before = {"workloads": workloads, "results": [{"id": "small", "samples_ns": [100] * 9,
        "peak_rss_bytes": 1000}]}
    candidate = {"workloads": workloads, "results": [{"id": "small", "samples_ns": [100] * 9,
        "peak_rss_bytes": 1000}]}
    monkeypatch.setattr("harness.project_analysis.ratios", lambda *_: (0.86, [0.73, 1.03]))

    report = paired_compare(before, candidate)

    assert not report["cases"][0]["regression_supported"]
    assert report["cases"][0]["regression_speedup_threshold"] == pytest.approx(1 / 1.05)
    assert report["regressions"] == []
    assert report["policy"]["regression_rule"].startswith("supported only when the upper endpoint")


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
                     "extension_loaded": False}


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


def test_reviewer_workload_summary_reports_decoded_string_facts():
    source = 'key = "text ' + "\\" + '"'
    manifest = {"schema_version": 1, "workloads": [{"id": "large", "role": "primary",
        "case": "valid", "module": "demo", "function": "parse", "args": [source],
        "kwargs": {}, "native_required": True, "native_calls_per_call": 1},
        {"id": "unicode", "role": "regression", "case": "valid", "module": "demo",
         "function": "parse", "args": ["aλ🧪"], "kwargs": {},
         "native_required": False, "native_calls_per_call": 0}]}

    summary = _review_workload_manifest(manifest)
    facts = summary["workloads"][0]["args"][0]

    assert facts["backslash_count"] == 1
    assert facts["decoded_value"] == source
    assert facts["last_codepoints"][-2:] == [ord("\\"), ord('"')]
    assert facts["last_text_repr"] == repr(source[-32:])
    assert facts["backslash_positions"] == [source.index("\\")]
    assert facts["double_quote_positions"] == [source.index('"'), len(source) - 1]
    assert "decoded Python values" in summary["encoding_note"]
    unicode_facts = summary["workloads"][1]["args"][0]
    assert unicode_facts["non_ascii_positions"] == [
        {"python_index": 1, "utf8_byte_offset": 1, "codepoint": ord("λ"), "utf8_width": 2},
        {"python_index": 2, "utf8_byte_offset": 3, "codepoint": ord("🧪"), "utf8_width": 4}]
    assert unicode_facts["utf8_surrogatepass_bytes"] == 7


def test_controller_acceptance_contract_lists_exact_semantic_and_performance_gates():
    manifest = {"schema_version": 1, "workloads": [{"id": "valid", "role": "primary",
        "case": "valid", "module": "demo", "function": "parse", "args": [],
        "kwargs": {}, "native_required": True, "native_calls_per_call": 3},
        {"id": "fallback", "role": "regression", "case": "fallback", "module": "demo",
         "function": "parse", "args": [], "kwargs": {}, "native_required": False,
         "native_calls_per_call": 0}]}
    profile = {"workload_opportunities": [{"path": "src/demo.py", "line": 1,
        "function": "parse", "estimated_runtime_return": .1, "workload_estimates": [
            {"workload_id": "valid", "role": "primary", "unprofiled_median_wall_seconds": .1,
             "overhead_adjusted_self_seconds": .08, "conservative_fraction": .25,
             "bound_formula": "adjusted / wall * conservative_fraction",
             "conservative_return_bound": .1, "reliable": True}]}],
        "allocation_sites": [{"path": "src/demo.py", "line": 1, "share": .2, "bytes": 20}]}

    contract = _controller_acceptance_contract(manifest, profile)

    assert [row["workload_id"] for row in contract["regression_checks"]] == ["valid", "fallback"]
    assert contract["regression_checks"][0]["candidate_helper_calls_per_public_call"] == 3
    assert "pos" in contract["regression_checks"][1]["exception_oracle"]
    assert contract["paired_performance_gate"]["samples"] == 9
    assert "repeated loop entries" in contract["workload_call_count_unit"]
    assert contract["multiple_entry_workloads"] == [{"workload_id": "valid",
        "helper_entries_per_public_call": 3,
        "entry_count_source": "controller-pinned workload contract; exact candidate map is validated before review"}]
    assert contract["python_string_offset_contract"]["python_str_indices"] == "Unicode code-point indices"
    assert "not interchangeable" in contract["python_string_offset_contract"]["utf8_byte_offsets"]
    assert "subclass" in contract["python_dynamic_dispatch_contract"]
    assert "correctness alone is not a performance pass" in contract["paired_performance_gate"]["regression_decider"]
    assert contract["allocation_assessment"]["status"] == "unmeasured"
    assert "screened and deferred" in contract["allocation_assessment"]["reason"]
    assert contract["allocation_assessment"]["top_sites"][0]["path"] == "src/demo.py"
    assert contract["cpu_screening_bounds"][0]["per_workload"][0]["bound_formula"]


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
