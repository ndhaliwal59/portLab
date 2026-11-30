"""Offline controller tests with real worker checkpoints and fake measurements."""

import asyncio
from collections import Counter
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness import project_analysis as workflow_analysis
from harness import project_checks as workflow_checks
from harness import project_package as workflow_package
from harness import project_profiling as workflow_profiling
from harness import project_review as workflow_review
from harness import project_run_state as workflow_state
from harness import project_writer as workflow_writer
from harness import runtime as workflow_runtime
from harness import project_workflow as workflow
from harness.config import load_config
from harness.git import Git
from harness.llm import FakeClient, fake_response
from harness.projects import prepare_project, approve_project_guide
from harness.store import Store


class ControllerStopped(BaseException):
    pass


def test_large_review_handoff_keeps_key_evidence_and_jails_paginated_artifacts(tmp_path, monkeypatch):
    diff = "--- reference/demo.py\n+++ candidate/demo.py\n" + "+record\n" * 3_000
    prompt = {"project": {"name": "demo"}, "diff": diff,
              "pristine_reference_sources": {"reference/demo.py": "pass\n" * 3_000},
              "review_instructions": "Review the candidate.",
              "verification_evidence": {"verification": {"check": {"returncode": 0}},
                  "performance": {"native_timed_calls": ["x" * 317_000],
                      "outputs_equivalent": True, "native_calls_verified": True,
                      "comparison": {"overall": {"speedup": 1.06}}}}}
    monkeypatch.setattr(workflow_checks, "sandbox_for", lambda *args: SimpleNamespace(preflight=lambda: None))
    monkeypatch.setattr(workflow_review, "sandbox_for", lambda *args: SimpleNamespace(preflight=lambda: None))
    monkeypatch.setattr(workflow, "sandbox_for", lambda *args: SimpleNamespace(preflight=lambda: None))

    contract = workflow_review._implementation_review_prompt(tmp_path, prompt)
    brief = json.loads(contract)
    registry = workflow_review._implementation_review_registry(tmp_path, load_config())

    assert len(contract.encode()) < 48 * 1024
    assert brief["verification_evidence"]["performance"]["comparison"]["overall"]["speedup"] == 1.06
    assert brief["pristine_reference_paths"] == ["reference/demo.py"]
    assert (tmp_path / brief["diff_artifact"]["path"]).read_text() == diff
    raw = brief["raw_review_context"]
    assert json.loads((tmp_path / raw["path"]).read_text()) == prompt
    page = registry.jail.read(raw["path"])
    assert 0 < page["next_byte"] <= 16 * 1024
    assert registry.jail.read(raw["path"], start_byte=page["next_byte"])["start_byte"] == page["next_byte"]


def test_helper_edit_invalidates_receipts(tmp_path, monkeypatch):
    native = tmp_path / "candidate/native/src"
    native.mkdir(parents=True)
    helper = native / "helper.rs"
    helper.write_text("pub fn first() {}")
    (tmp_path / "project.json").write_text("{}")
    calls = []

    def check(_checks, command, **kwargs):
        calls.append(command)
        return {"returncode": 0, "timed_out": False}

    monkeypatch.setattr(workflow_checks.ProjectChecks, "_run", check)
    checks = workflow_checks.ProjectChecks(tmp_path, SimpleNamespace(scratch=tmp_path), [], 30, 2000)
    before = checks.run("clippy")["validation_input_sha256"]
    assert checks.run("clippy")["reused"]
    helper.write_text("pub fn other() {}")
    assert checks.run("clippy")["validation_input_sha256"] != before
    assert calls == ["clippy", "clippy"]


@pytest.mark.parametrize("restart", ["submission", "acceptance", "final-repair", "final-repair-resume",
                                    "failed-checks", "duplicate", "limit", "writer-repair-resume",
                                    "distinct-symbols"])
def test_cumulative_worker_delivery(tmp_path, monkeypatch, restart):
    source = tmp_path / "source"
    (source / "demo").mkdir(parents=True)
    (source / "demo/__init__.py").touch()
    for name in ("first", "second", "followup"):
        (source / f"demo/{name}.py").write_text(f"def {name}(value):\n    return value\n")
    (source / "tests").mkdir()
    (source / "tests/test_demo.py").write_text("def test_demo(): assert True\n")
    (source / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "1.0.0"\n')
    controller = tmp_path / "controller"
    spec = prepare_project(str(source), root=controller)
    approve_project_guide(spec.id, "fixture reviewer", controller)
    root = Path(spec.root)
    evidence = root / "runs/bundle"
    workflow_runtime.dump(evidence / "reference-profile.json", {"reference": {"passed": True}})
    workflow_runtime.dump(evidence / "research-profile.json", {})
    monkeypatch.setattr(workflow, "profile_evidence_current", lambda report: True)

    members = [{"id": f"demo/{name}.py::{name}::1", "file": f"demo/{name}.py", "line": 1,
                "function": name, "qualname": name, "tests": ["tests/test_demo.py"],
                "test_node_ids": ["tests/test_demo.py::test_demo"]}
               for name in ("first", "followup", "second")]
    plan = {"decision_state": "actionable", "function_inventory": members,
            "tasks": [{"id": "first-operation", "entry_root": members[0]["id"],
                       "member_ids": [members[0]["id"], members[1]["id"]], "workload_ids": ["primary"]},
                      {"id": "second-operation", "entry_root": members[2]["id"],
                       "member_ids": [members[2]["id"]], "workload_ids": ["primary"]}]}
    manifest = {"schema_version": 1, "workloads": [
        {"id": "primary", "module": "demo.first", "function": "first", "role": "primary",
         "args": [2], "kwargs": {}, "native_required": True, "native_calls_per_call": 1,
         "native_observation_module": "demo", "case": "valid"},
        {"id": "fallback", "module": "demo.first", "function": "first", "role": "regression",
         "args": [0], "kwargs": {}, "native_required": False, "native_calls_per_call": 0,
         "native_observation_module": "demo", "case": "fallback"}]}
    distinct_symbols = restart == "distinct-symbols"
    if distinct_symbols:
        manifest["workloads"].append({**manifest["workloads"][0], "id": "secondary", "args": [3]})
    workflow_runtime.dump(evidence / "research-plan.json", plan)
    monkeypatch.setattr(workflow_profiling, "_ensure_discovery_plan", lambda *args, **kwargs: ((plan, manifest), None))

    reference = tmp_path / "reference.whl"
    reference.write_bytes(b"reference")
    reference_site = tmp_path / "reference-site"
    reference_site.mkdir()
    workflow_runtime.dump(evidence / "project-baseline.json", {"source_hash": spec.source_hash,
        "configuration_hash": spec.configuration_hash, "environment_lock_hash": None,
        "result": {"passed": True, "reference_wheel": {"path": str(reference),
            "sha256": hashlib.sha256(reference.read_bytes()).hexdigest(),
            "installation": {"site": str(reference_site), "site_sha256": workflow_package.installed_site_hash(reference_site)}}}})
    monkeypatch.setattr(workflow_checks, "sandbox_for", lambda root, readable, writable, scratch:
        SimpleNamespace(scratch=scratch, preflight=lambda: None))
    monkeypatch.setattr(workflow_review, "sandbox_for", lambda root, readable, writable, scratch:
        SimpleNamespace(scratch=scratch, preflight=lambda: None))
    monkeypatch.setattr(workflow, "sandbox_for", lambda root, readable, writable, scratch:
        SimpleNamespace(scratch=scratch, preflight=lambda: None))
    monkeypatch.setattr(workflow_checks, "locked_wheels", lambda *args, **kwargs: [])
    monkeypatch.setattr(workflow_checks, "install_wheel", lambda *args: None)
    monkeypatch.setattr(workflow, "install_wheel", lambda *args: None)

    calls = Counter()
    interrupted = False
    final_repair = restart.startswith("final-repair")
    writer_repair = restart == "writer-repair-resume"

    def verifier(checks, command, *, selector=None, selectors=None, test_ids=None):
        nonlocal interrupted
        if command in {"benchmark", "smoke"}:
            return getattr(checks, command)()
        calls[command, tuple(test_ids or [])] += 1
        if restart == "submission" and command == "check" and not interrupted:
            interrupted = True
            raise ControllerStopped()
        if (restart == "final-repair-resume" and command == "check" and not interrupted and
                "# final repair" in (checks.root / "candidate/demo/first.py").read_text()):
            interrupted = True
            raise ControllerStopped()
        if restart in {"failed-checks", "duplicate"} and command == "clippy" and calls[command, ()] == 1:
            return {"returncode": 1, "timed_out": False, "output": "fixture compiler diagnostic"}
        if writer_repair and command == "check" and "# needs repair" in (
                checks.root / "candidate/demo/first.py").read_text():
            return {"returncode": 1, "timed_out": False, "output": "fix the existing candidate"}
        result = {"returncode": 0, "timed_out": False, "passed": True}
        if command == "wheel":
            site = checks.sandbox.scratch / "installed"
            site.mkdir(parents=True, exist_ok=True)
            checks.candidate_fingerprint = workflow_checks._candidate_output_fingerprint(checks.root)
            checks.final_wheel = site.parent / "demo-1.0-py3-none-any.whl"
            checks.final_wheel.write_text(checks.candidate_fingerprint)
            checks.installed_site = site
            result.update(final_wheel=str(checks.final_wheel),
                          final_wheel_sha256=hashlib.sha256(checks.final_wheel.read_bytes()).hexdigest(),
                          installation={"site": str(site), "site_sha256": workflow_package.installed_site_hash(site)})
            checks.wheel_receipt = result
        return result

    monkeypatch.setattr(workflow_checks.ProjectChecks, "_run", verifier)

    def workloads(spec, manifest, tree, *, samples=1, timing_mode="smoke", **kwargs):
        batches = {"search": 3, "final": 9, "smoke": 1}[timing_mode]
        rows = []
        for item in manifest["workloads"]:
            count = item["native_calls_per_call"] if tree == "candidate" else 0
            rows.append({"id": item["id"], "role": item["role"], "result": {"value": item["args"][0]},
                         "native_timed_calls": [{"delta": count * batches, "expected": count * batches,
                             "observed_calls_per_invocation": count, "timed_invocations": batches,
                             "timing_batch_aligned": True, "extension_loaded": tree == "candidate",
                             "symbols": {spec.adapter["extension_import_name"] + "." +
                                ("secondary" if item["id"] == "secondary" else "compute"): count}}] * samples})
        return {"results": rows}

    monkeypatch.setattr(workflow_checks, "execute_workloads", workloads)
    monkeypatch.setattr(workflow_profiling, "execute_workloads", workloads)
    monkeypatch.setattr(workflow, "execute_workloads", workloads)

    def paired(spec, manifest, *args, samples, mode, **kwargs):
        calls[mode] += 1
        before, after = (workloads(spec, manifest, tree, samples=samples, timing_mode=mode)
                         for tree in ("reference", "candidate"))
        if restart in {"failed-checks", "duplicate"} and mode == "search" and calls[mode] == 1:
            after["results"][0]["native_timed_calls"] = [
                {**row, "delta": 0} for row in after["results"][0]["native_timed_calls"]]
        return before, after

    monkeypatch.setattr(workflow_checks, "execute_paired_workloads", paired)
    monkeypatch.setattr(workflow, "execute_paired_workloads", paired)

    def compare(reference, candidate, *, minimum_improvement):
        passed = not (final_repair and minimum_improvement == .05 and calls["final"] == 1)
        interval = [1.15, 1.20] if passed else [1.02, 1.03]
        return {"passed": passed, "overall": {"speedup": interval[0], "speedup_ci95": interval},
                "cases": [], "regressions": []}

    monkeypatch.setattr(workflow_checks, "paired_compare", compare)
    monkeypatch.setattr(workflow, "paired_compare", compare)

    progress = {"rationale": "keep the public operation intact", "expected_effect": "reduce runtime",
                "uncertainty": "conversion overhead", "decisions": [], "completed_work": [],
                "next_actions": [], "blockers": []}
    helper = "candidate/native/src/granted.rs"

    def write_attempt(name, member_id, *, grant=False, repair=False, native_calls=1, edit=None):
        path = f"candidate/demo/{name}.py"
        extra = [("grant", "request_scope", {"paths": [helper], "reason": "native helper"}),
                 ("write-helper", "write_file", {"path": helper, "content": "pub fn helper() {}\n"})] if grant else []
        outputs = [path, *([helper] if grant else [])]
        payload = {"status": "done", "files_changed": outputs, "deviations": [], "blockers": [],
                   "notes": "ready for controller verification", "implemented_member_ids": [member_id],
                   "native_entry_points": ["compute"],
                   "native_calls_per_public_call": {"primary": native_calls, "fallback": 0}}
        if distinct_symbols:
            payload["native_calls_per_public_call"]["secondary"] = int(name != "first")
            if name == "followup":
                payload["native_entry_points"] = ["secondary"]
        if edit is None:
            comment = "final repair" if repair else "port"
            edit = ("write", "write_file", {"path": path,
                    "content": f"def {name}(value):\n    # {comment}\n    return value\n"})
        return [
            fake_response(("progress", "save_progress", progress), *extra,
                edit,
                ("wheel", "run_cmd", {"command_id": "wheel"}),
                ("targeted", "run_cmd", {"command_id": "mapped_tests", "selector": "candidate/tests/test_demo.py",
                                         "test_ids": ["tests/test_demo.py::test_demo"]})),
            fake_response(*[(f"commit-{index}", "commit_file", {"path": path, "message": "Retain candidate output"})
                            for index, path in enumerate(outputs)],
                          ("submit", "submit_result", payload)),
        ]

    approve = fake_response(("approve", "submit_review", {"verdict": "approve", "issues": []}))
    responses = write_attempt("first", members[0]["id"], grant=True)
    if writer_repair:
        first = "candidate/demo/first.py"
        responses = [fake_response(
            ("progress", "save_progress", {key: progress[key] for key in (
                "rationale", "expected_effect", "uncertainty")}),
            ("grant", "request_scope", {"paths": [helper], "reason": "native helper"}),
            ("helper", "write_file", {"path": helper, "content": "pub fn helper() {}\n"}),
            ("write", "patch_file", {"path": first, "old_text": "    return value",
                                     "new_text": "    # needs repair\n    return value"}),
            *[(f"check-{i}", "run_cmd", {"command_id": "check"}) for i in range(3)]),
            *write_attempt("first", members[0]["id"], edit=("repair", "patch_file", {
                "path": first, "old_text": "# needs repair", "new_text": "# port"}))]
    if restart in {"failed-checks", "duplicate"}:
        responses += write_attempt("first", members[0]["id"], grant=True)
        responses += write_attempt("first", members[0]["id"], grant=True,
                                   native_calls=2 if restart == "failed-checks" else 1)
    if restart not in {"limit", "duplicate"}:
        responses += write_attempt("followup", members[1]["id"])
    if restart != "limit":
        responses += write_attempt("second", members[2]["id"])
    responses.append(approve)
    if final_repair:
        responses.extend([*write_attempt("first", members[0]["id"], repair=True), approve])
    client = FakeClient(responses)
    if restart == "acceptance" or writer_repair:
        git_run = Git._run

        def halt_once(git, *args, **kwargs):
            nonlocal interrupted
            if (not interrupted and writer_repair and args[:3] == (
                    "commit", "--only", "-m") and args[3] == "Checkpoint candidate for bounded writer repair"):
                git_run(git, *args, **kwargs)
                interrupted = True
                raise ControllerStopped()
            if (not interrupted and restart == "acceptance" and git.root == root and
                    args[:2] == ("commit", "-m") and args[2].startswith("PortLab accept ")):
                interrupted = True
                raise ControllerStopped()
            return git_run(git, *args, **kwargs)

        monkeypatch.setattr(Git, "_run", halt_once)

    store = Store(tmp_path / "store")
    config = load_config()
    try:
        run_id = workflow_state.create_project_run(spec, store)
        if restart == "limit":
            task, base = workflow_writer._prepare_writer_task(spec, run_id)
            _, frozen_hash = workflow_analysis.save_workloads(spec, manifest)
            state_path, state = workflow_state._optimizer_state(task, spec, run_id, frozen_hash, base)
            state["search_measurements"] = [{"region_id": "already-measured"}] * 15
            workflow_runtime.dump(state_path, state)
        if restart in {"submission", "acceptance", "final-repair-resume"} or writer_repair:
            with pytest.raises(ControllerStopped):
                asyncio.run(workflow.execute_project_run(spec, run_id, client, store, config))
        result = asyncio.run(workflow.execute_project_run(spec, run_id, client, store, config))
    finally:
        store.close()
    assert result["state"] == "accepted", result
    assert calls["search"] == {"limit": 1, "duplicate": 2, "failed-checks": 4}.get(restart, 4 if final_repair else 3)
    assert calls["final"] == (2 if final_repair else 1)
    if restart in {"submission", "acceptance", "final-repair", "final-repair-resume"}:
        assert calls["wheel", ()] == 3 + int(final_repair) + int(restart in {"submission", "final-repair-resume"})
        assert calls["mapped_tests", ()] == 3 + int(final_repair)
        assert calls["mapped_tests", ("tests/test_demo.py::test_demo",)] == 3 + int(final_repair)
    if restart == "duplicate":
        assert not (root / helper).exists()
        assert "candidate/demo/first.py" not in result["output_hashes"]
    else:
        assert helper in result["output_hashes"]
        assert (root / helper).is_file()
    prompts = []
    for request in client.requests:
        content = request["messages"][0]["content"]
        if content.startswith("Read the complete task prompt at "):
            relative = content.split(" at ", 1)[1].split(" (sha256 ", 1)[0]
            content = (Path(result["task"]) / relative).read_text()
        prompts.append(json.loads(content))
    if restart not in {"failed-checks", "duplicate", "limit"} and not writer_repair:
        assert prompts[2]["assigned_member_ids"] == [members[1]["id"]]
    if writer_repair:
        repair = prompts[1]["boundary_summary"]
        assert repair["failed_check"] == "check"
        assert repair["diagnostic"] == "fix the existing candidate"
        task_git = Git(Path(result["task"]))
        assert "# needs repair" in task_git._run("show", f"{repair['repair_checkpoint']}:candidate/demo/first.py")
        assert "# port" in (root / "candidate/demo/first.py").read_text()
    if distinct_symbols:
        contract = json.loads((Path(result["task"]) / "runs/bundle/candidate-native-call-contract.json").read_text())
        assert contract["native_entry_points"] == ["compute", "secondary"]
    assert prompts[0]["mapped_pytest_nodes"] == ["tests/test_demo.py::test_demo"]
    if restart != "duplicate":
        assert any("+pub fn helper() {}" in prompt.get("diff", "") for prompt in prompts)
    if final_repair:
        reviews = [prompt for prompt in prompts if "review_instructions" in prompt]
        assert len(reviews) == 2
        assert "+    # final repair" in reviews[-1]["diff"]
    if restart in {"failed-checks", "duplicate"}:
        first_failure, second_failure = (prompts[index]["boundary_summary"] for index in (2, 4))
        assert first_failure["failed_check"] == "clippy"
        assert first_failure["diagnostic"] == "fixture compiler diagnostic"
        assert second_failure["workload_ids"] == ["primary"]
        assert second_failure["next_check"] == "smoke"
        for failure in (first_failure, second_failure):
            artifact = failure["artifact"]
            assert hashlib.sha256((Path(result["task"]) / artifact["path"]).read_bytes()).hexdigest() == artifact["sha256"]
