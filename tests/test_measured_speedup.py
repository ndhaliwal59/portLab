"""Offline regressions for compact delivery, connected boundaries, and search evidence."""
import asyncio
import hashlib
import json
from pathlib import Path

import pytest

from harness.agent import run_agent
from harness.budget import Budget
from harness.config import load_config
from harness.git import Git
from harness.llm import FakeClient, fake_response
from harness.projects import _default_guide
from harness.project_workflow import (
    _account_member_submission, _artifact_record, _close_measured_members,
    _handoff_blocked, _next_open_task, _optimizer_state, _proposal_covers_boundary_cost,
    _read_artifact_completely, _record_optimizer_round, _search_round_action,
    _validate_task_delivery, _writer_task_contract)
from harness.report import project_performance_evidence, project_speedup_summary
from harness.sandbox import Jail
from harness.store import Store
from harness.tools import Registry


COLLECTED_PROMPT = Path(
    "/Users/nishan/portLab/runs/cloud/19cc321f7bd2/collected/worker-0/runs/bundle/"
    "session-prompt-project-writer-5ea059b0c674bad02d54-round-2-0.md")


def _paginate(jail, name):
    offset = 0
    pieces = []
    while True:
        page = jail.read(name, start_byte=offset)
        content = page["content"]
        assert content or not page["truncated"]
        if page["truncated"]:
            assert content
            assert page["next_byte"] > offset
        pieces.append(content)
        if page["next_byte"] is None:
            break
        offset = page["next_byte"]
    return "".join(pieces)


def test_oversized_line_and_unicode_page_to_the_end(tmp_path):
    huge = "x" * 266_019
    emoji = "🙂" * 80_000
    (tmp_path / "prompt.md").write_text(huge, encoding="utf-8")
    (tmp_path / "unicode.md").write_text(emoji, encoding="utf-8")
    (tmp_path / "secret.md").write_text("no", encoding="utf-8")
    jail = Jail(tmp_path, ["prompt.md", "unicode.md"], [], max_bytes=4096)
    assert _paginate(jail, "prompt.md") == huge
    assert hashlib.sha256(_paginate(jail, "unicode.md").encode()).hexdigest() == hashlib.sha256(
        emoji.encode()).hexdigest()
    first = jail.read("unicode.md", start_byte=0)
    assert first["content"]
    first["content"].encode("utf-8")
    with pytest.raises(PermissionError):
        jail.read("secret.md")
    if COLLECTED_PROMPT.is_file():
        collected = Jail(COLLECTED_PROMPT.parent, [COLLECTED_PROMPT.name], [], max_bytes=8192)
        assert _paginate(collected, COLLECTED_PROMPT.name) == COLLECTED_PROMPT.read_text(encoding="utf-8")


def test_inline_contract_survives_compaction_and_restart(tmp_path):
    (tmp_path / "output.rs").write_text("before\n")
    blob = tmp_path / "blob.txt"
    blob.write_text("y" * 3_000_000)
    store = Store(tmp_path / "runs")
    store.create("test", {"module": "fixture"})
    config = load_config()
    config["limits"]["context_compaction_bytes"] = 2 * 1024 * 1024
    jail = Jail(tmp_path, ["output.rs", "blob.txt"], ["output.rs"], max_bytes=4_000_000)
    git = Git(tmp_path)
    git._run("init", "--initial-branch=port/test")
    (tmp_path / ".gitignore").write_text("runs/\nblob.txt\n")
    git.checkpoint(".gitignore", "Ignore controller evidence")
    git.checkpoint("output.rs", "Record initial output")

    class Checks:
        def run(self, command_id, selector=None):
            return {"returncode": 0, "output": "ok"}

    registry = Registry(jail, Checks(), git, allowed_commands={"smoke"})
    contract = json.dumps({"contract": "portlab-writer-v1", "assigned_member_ids": ["decode"]},
                          separators=(",", ":"))
    client = FakeClient([
        fake_response(("read", "read_file", {"path": "blob.txt", "start_byte": 0})),
        fake_response(("done", "submit_result", {
            "status": "done", "files_changed": [], "deviations": [], "blockers": [],
            "notes": "read only", "implemented_member_ids": ["decode"],
            "native_entry_points": ["compute"], "native_calls_per_public_call": {"workload": 1}})),
    ])
    outcome = asyncio.run(run_agent(client, registry, store, "test", "writer", [], contract,
                                    "claude-sonnet-5-5", config,
                                    Budget.restore(config["limits"], store.events("test"))))
    assert outcome.status == "submitted"
    assert contract in client.requests[0]["messages"][0]["content"]
    assert contract in client.requests[1]["messages"][0]["content"]
    checkpoint = [event for event in store.events("test") if event["kind"] == "context_checkpoint"][-1]
    assert contract in checkpoint["payload"]["messages"][0]["content"]
    restarted = FakeClient([])
    again = asyncio.run(run_agent(restarted, registry, store, "test", "writer", [], contract,
                                  "claude-sonnet-5-5", config,
                                  Budget.restore(config["limits"], store.events("test"))))
    assert again.status == "submitted"
    assert restarted.requests == []
    store.close()


def test_fake_worker_edits_bridge_and_helper_without_finishing_the_packet(tmp_path):
    bridge = tmp_path / "candidate/pkg/codec.py"
    bridge.parent.mkdir(parents=True)
    bridge.write_text("def decode(data):\n    return data\n\ndef encode(value):\n    return value\n")
    native = tmp_path / "candidate/native/src"
    native.mkdir(parents=True)
    (native / "lib.rs").write_text("fn unused() {}\n")
    evidence = tmp_path / "runs/bundle/worker-workloads.json"
    evidence.parent.mkdir(parents=True)
    evidence.write_text('{"workloads":[{"id":"primary","role":"primary"}]}\n')
    outputs = ["candidate/native/src/boundary_packet.rs", "candidate/native/src/lib.rs",
               "candidate/pkg/codec.py"]
    readable = ["candidate/pkg/codec.py", "candidate/native/src/lib.rs",
                "runs/bundle/worker-workloads.json", "OPTIMIZING.md"]
    (tmp_path / "OPTIMIZING.md").write_text("guide\n")
    jail = Jail(tmp_path, readable, outputs)
    artifacts = [_artifact_record(tmp_path, relative) for relative in
                 ("runs/bundle/worker-workloads.json", "OPTIMIZING.md")]
    contract, text = _writer_task_contract(
        assigned_member_ids=["decode", "encode"], readable=readable, writable=outputs,
        mapped_tests=["tests/test_codec.py"], workloads={"workloads": [
            {"id": "primary", "role": "primary", "native_call_constraint": "one call"}]},
        extension_name="pkg._portlab_native",
        evidence={"workloads": "runs/bundle/worker-workloads.json", "artifacts": artifacts},
        prompt_kind="fresh-boundary")
    assert "prior_search_round" not in text
    assert len(text.encode()) < 48 * 1024
    assert _validate_task_delivery(contract, jail, "pkg._portlab_native", ["tests/test_codec.py"]) == []
    assert _read_artifact_completely(jail, artifacts[0]["path"], artifacts[0]["sha256"])
    denied = Jail(tmp_path, readable, outputs + ["candidate/native/Cargo.toml"])
    errors = _validate_task_delivery(contract, denied, "pkg._portlab_native", ["tests/test_codec.py"])
    blocked = _handoff_blocked(tmp_path, errors)
    assert blocked["blocker"]["stage"] == "handoff"
    assert blocked["blocker"]["code"] == "task-delivery-invalid"
    assert blocked["optimization_pending"] is True
    assert "ranked_search_exhausted" not in json.dumps(blocked)

    members = [{"id": "encode", "shape": "unclassified", "primary_share": 0.0},
               {"id": "decode", "shape": "numeric-loop", "primary_share": 0.2}]
    with pytest.raises(ValueError, match="tiny helper"):
        _proposal_covers_boundary_cost({
            "boundary_member_ids": ["encode"], "expected_crossing_counts": {"primary": 1},
            "crossing_costs": "conversion retained callback", "argument_shapes": "",
            "proposed_native_boundary": ""}, members, {"ffi": 0.01, "conversion": {"bytes": 0.01}})
    accepted = _proposal_covers_boundary_cost({
        "boundary_member_ids": ["decode"], "expected_crossing_counts": {"primary": 1},
        "crossing_costs": "conversion retained callback", "argument_shapes": "bytes",
        "proposed_native_boundary": "complete decode loop"}, members,
        {"ffi": 0.01, "conversion": {"bytes": 0.01}})
    assert accepted["substantial"] is True

    git = Git(tmp_path)
    git._run("init", "--initial-branch=port/test")
    (tmp_path / ".gitignore").write_text("runs/\n")
    git.checkpoint(".gitignore", "Ignore controller evidence")
    git.checkpoint("candidate/pkg/codec.py", "Record bridge")
    git.checkpoint("candidate/native/src/lib.rs", "Record native entry")
    git.checkpoint("OPTIMIZING.md", "Record guide")

    class Checks:
        def run(self, command_id, selector=None):
            assert command_id == "smoke"
            return {"returncode": 0, "output": "smoke passed"}

        def validate_result(self, result):
            implemented, deferred = _account_member_submission(
                ["decode", "encode"], result.get("implemented_member_ids"), result.get("deferred_members"))
            result["implemented_member_ids"] = implemented
            result["deferred_members"] = deferred

    progress = {"decisions": ["port encode only"], "completed_work": [], "next_actions": ["measure"],
        "blockers": [], "proposed_native_boundary": "complete encode operation",
        "native_representation": "Rust bytes", "measured_entry_points": ["encode"],
        "connected_helpers": ["encode_native"], "boundary_member_ids": ["encode"],
        "expected_crossing_counts": {"primary": 1}, "call_counts": {"primary": 1},
        "argument_shapes": "bytes input",
        "crossing_costs": "conversion, retained Python, and callback costs included"}
    registry = Registry(jail, Checks(), git, allowed_commands={"smoke"}, require_progress=True,
                        boundary_evaluator=lambda value: _proposal_covers_boundary_cost(
                            value, [{"id": "encode", "shape": "numeric-loop", "primary_share": 0.2}],
                            {"ffi": 1e-8, "conversion": {"bytes": 0.0}}))
    store = Store(tmp_path / "runs")
    store.create("worker", {"module": "fixture"})
    config = load_config()
    done = {"status": "done", "files_changed": ["candidate/pkg/codec.py",
            "candidate/native/src/boundary_packet.rs"], "deviations": [], "blockers": [],
            "notes": "implemented encode and deferred decode", "implemented_member_ids": ["encode"],
            "deferred_members": [{"id": "decode", "reason": "decoder loop remains pending"}],
            "native_entry_points": ["encode_native"], "native_calls_per_public_call": {"primary": 1}}
    client = FakeClient([
        fake_response(("progress", "save_progress", progress),
                      ("bridge", "patch_file", {"path": "candidate/pkg/codec.py",
                          "old_text": "def encode(value):\n    return value\n",
                          "new_text": "def encode(value):\n    return _native.encode(value)\n"}),
                      ("helper", "write_file", {"path": "candidate/native/src/boundary_packet.rs",
                          "content": "pub fn encode_native() {}\n"}),
                      ("smoke", "run_cmd", {"command_id": "smoke"})),
        fake_response(("checkpoint-bridge", "commit_file", {"path": "candidate/pkg/codec.py",
                          "message": "Keep the Python bridge"}),
                      ("checkpoint-helper", "commit_file",
                          {"path": "candidate/native/src/boundary_packet.rs", "message": "Add boundary helper"}),
                      ("done", "submit_result", done)),
    ])
    outcome = asyncio.run(run_agent(client, registry, store, "worker", "writer", [], text,
                                    "claude-sonnet-5-5", config,
                                    Budget.restore(config["limits"], store.events("worker"))))
    assert outcome.status == "submitted", outcome.reason
    assert outcome.result["implemented_member_ids"] == ["encode"]
    assert outcome.result["deferred_members"][0]["id"] == "decode"
    state = {"rounds": [], "boundary_failures": {}, "measured_member_ids": [],
             "retained_member_ids": [], "closed_member_ids": [], "completed_regions": [],
             "serial_packets": True, "best_wheel_sha256": None}
    receipt = {"region_id": "packet", "boundary_key": "encode", "gain": False, "round": 1,
               "implemented_member_ids": ["encode"], "comparison": {"interval": [0.9, 0.95]},
               "outputs_equivalent": True, "native_calls_verified": True, "receipt_hash": "a"}
    assert _record_optimizer_round(state, receipt) is True
    _close_measured_members(state, ["encode"], gained=False, promising=False)
    region = {"id": "packet", "writer_member_ids": ["decode", "encode"], "writer_packet_id": "packet"}
    opened = _next_open_task([region], state)
    assert opened["writer_member_ids"] == ["decode"]
    assert "packet" not in state["completed_regions"]
    state["pending_member_ids"] = ["decode"]
    assert _search_round_action(state, [region], "packet", 3) == "next"
    store.close()


def test_schema_three_optimizer_state_cannot_resume(tmp_path):
    class Spec:
        id = "demo"
        source_hash = "source"
        configuration_hash = "config"
        guide_hash = "guide"

    path = tmp_path / "runs/controller/optimizer-state.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"schema_version": 3, "run_id": "run", "project_id": "demo",
                                "source_hash": "source", "configuration_hash": "config",
                                "guide_hash": "guide", "workload_hash": "work"}))
    with pytest.raises(ValueError, match="schema 3 and older"):
        _optimizer_state(tmp_path, Spec(), "run", "work", "base")
    path.unlink()
    _, fresh = _optimizer_state(tmp_path, Spec(), "run", "work", "base")
    assert fresh["schema_version"] == 4


def test_rejected_search_shapes_stay_unaccepted():
    comparison = {"cases": [{"id": "primary", "speedup": 0.8, "role": "primary"}],
                  "overall": {"speedup": 0.8, "workload_ids": ["primary"],
                              "interval": [0.7, 0.9]}, "regressions": []}
    transcript = {"kind": "optimizer_search_round", "payload": {
        "comparison": comparison, "gain": False, "region_id": "hpack.py::encode_integer",
        "outputs_equivalent": True, "native_calls_verified": True,
        "implemented_member_ids": ["encode_integer"], "candidate_wheel_sha256": "wheel",
        "source_hash": "source", "binding": {"workload_hash": "frozen"}}}
    nested = {"kind": "optimizer_search_round", "payload": {
        "gain": False, "measurement": {
            "comparison": comparison, "measurement_mode": "search",
            "implemented_member_ids": ["encode_integer"], "candidate_wheel_sha256": "wheel",
            "source_hash": "source", "workload_hash": "frozen"}}}
    for event in (transcript, nested):
        summary = project_speedup_summary([event])
        assert summary is not None
        row = project_performance_evidence([event])[0]
        assert row["accepted"] is False
        assert row["acceptance"] == "unaccepted"
        assert row["implemented_member_ids"] == ["encode_integer"]
        assert row["rejection_reason"]


def test_generated_guide_states_boundary_policy_without_recording_approval(tmp_path):
    guide = _default_guide("hpack", "4.2.0", "a" * 64)
    assert "at least 1%" in guide
    assert "at least 5%" in guide
    assert "close that boundary only" in guide
    assert "One repair" in guide
    assert "not performance evidence" in guide
    assert hashlib.sha256(guide.encode()).hexdigest() != (
        "246230a514d76f4f51305ba5dd18f1f6518e5df40bfa773e08cf44e33f7e8334")
    assert not (tmp_path / "guide-approval.json").exists()


def test_infrastructure_receipt_does_not_count_as_a_failed_experiment():
    state = {"rounds": [], "boundary_failures": {}, "no_gain_streak": 0,
             "measured_member_ids": [], "retained_member_ids": []}
    assert _record_optimizer_round(state, {"infrastructure": True, "gain": False, "round": 1,
                                           "receipt_hash": "infra", "region_id": "packet"})
    assert state["no_gain_streak"] == 0
    assert state["boundary_failures"] == {}
