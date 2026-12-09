import json
from pathlib import Path

from harness.runview import build_run_view, run_view_from_store, stable_fingerprint
from harness.store import Store

FIXTURES = Path(__file__).parent / "fixtures" / "runview"


def _load(name):
    folder = FIXTURES / name
    run = json.loads((folder / "run.json").read_text())
    events = json.loads((folder / "events.json").read_text())
    return build_run_view(run, events, [])


def test_new_run_projection_and_capability_matrix():
    view = _load("new")
    assert view["capabilities"] == {
        "header": "full", "environment": "full", "timeline": "full",
        "agents": "full", "hotspots": "full", "baseline": "full",
        "rounds": "full", "files": "full", "metrics": "full",
        "verification": "full", "review": "full", "logs": "partial",
        "final": "full", "artifacts": "full", "patch": "partial",
    }
    assert view["run"]["project"] == "sqlparse"
    assert view["environment"]["region"] == "nyc3"
    assert view["timeline"][0]["seq"] == 1
    assert view["timeline"][0]["offset_ms"] == 0
    offsets = [row["offset_ms"] for row in view["timeline"]]
    assert offsets == sorted(offsets)
    research = next(row for row in view["phases"] if row["phase"] == "research")
    assert research["start_ms"] == 1001000
    assert research["end_ms"] == 1010000
    session = next(row for row in view["sessions"] if row["session"] == "writer-1")
    assert session["role"] == "writer"
    assert session["turns"] == 2
    assert session["tokens"] == 2000
    assert session["status"] == "submitted"
    assert view["hotspots"][0]["status"] == "candidate_accepted"
    assert view["baseline"]["results"][0]["median_ns"] == 1000000
    assert view["rounds"][0]["gain"] == 1.25
    assert view["rounds"][0]["verification"][0]["passed"] is True
    assert view["files"][0]["path"] == "src/core.py"
    assert view["files"][0]["additions"] == 12
    assert view["final"]["overall"] == 1.24
    assert any(row["kind"] == "run_finished" for row in view["timeline"])
    assert view["artifacts"][0]["path"] == "report.json"


def test_legacy_run_degrades_panel_by_panel():
    view = _load("legacy")
    caps = view["capabilities"]
    assert caps["header"] == "full"
    assert caps["environment"] == "unavailable"
    assert caps["timeline"] == "partial"
    assert caps["agents"] == "partial"
    assert caps["hotspots"] == "partial"
    assert caps["baseline"] == "partial"
    assert caps["rounds"] == "partial"
    assert caps["files"] == "partial"
    assert caps["verification"] == "partial"
    assert caps["review"] == "full"
    assert caps["final"] == "full"
    assert view["environment"] is None
    assert view["phases"][0]["status"] == "inferred"
    assert view["sessions"][0]["session"] == "writer-1"
    assert view["hotspots"][0]["id"] == "legacy.hot"
    assert view["rounds"][0]["gain"] == 1.2
    assert view["files"][0]["additions"] is None
    assert view["verification"][0]["command"] == "mapped_tests"
    assert view["final"]["accepted_commit"] == "b" * 40


def test_terminal_states_render_without_events():
    runs = json.loads((FIXTURES / "states" / "states.json").read_text())
    assert {run["state"] for run in runs} == {
        "accepted", "no_worthwhile_hotspot", "blocked", "paused", "failed"}
    for run in runs:
        view = build_run_view(run, [], [])
        assert view["run"]["state"] == run["state"]
        assert view["timeline"] == []
        assert view["environment"] is None
        assert view["capabilities"]["timeline"] == "unavailable"
        assert view["capabilities"]["final"] == "unavailable"


def test_new_run_golden_fingerprint():
    snapshot = json.loads((FIXTURES / "new" / "snapshot.json").read_text())
    view = _load("new")
    assert stable_fingerprint(view) == snapshot["fingerprint"]
    assert view["capabilities"] == snapshot["capabilities"]


def test_legacy_run_golden_fingerprint():
    snapshot = json.loads((FIXTURES / "legacy" / "snapshot.json").read_text())
    view = _load("legacy")
    assert stable_fingerprint(view) == snapshot["fingerprint"]
    assert view["capabilities"] == snapshot["capabilities"]


def test_paired_phase_wins_over_duplicate_project_phase():
    run = {"job_id": "mixed", "run_id": "mixed", "state": "accepted"}
    events = [
        {"seq": 1, "at": 10.0, "kind": "phase", "payload": {"phase": "research", "status": "start"}},
        {"seq": 2, "at": 11.0, "kind": "project_phase", "payload": {"phase": "research"}},
        {"seq": 3, "at": 20.0, "kind": "phase", "payload": {"phase": "research", "status": "end"}},
    ]
    view = build_run_view(run, events, [])
    assert [row["phase"] for row in view["phases"]] == ["research"]
    assert view["phases"][0]["end_ms"] == 20000


def test_run_view_from_local_store(tmp_path):
    store = Store(tmp_path / "runs")
    store.create("abc123abc123", {
        "project_id": "sqlparse-1",
        "project": {"id": "sqlparse-1", "name": "sqlparse", "version": "0.5.0",
                    "target": "sqlparse", "source_hash": "s", "guide_hash": "g"},
        "source_hash": "s", "guide_hash": "g", "configuration_hash": "c",
        "workload_hash": "w"})
    store.state("abc123abc123", "accepted")
    store.event("abc123abc123", "project_phase", {"phase": "research"})
    view = run_view_from_store(store, "abc123abc123")
    assert view["run"]["project"] == "sqlparse"
    assert view["run"]["state"] == "accepted"
    assert any(row["kind"] == "project_phase" for row in view["timeline"])



def test_replay_evidence_projects_receipts_without_raw_bodies():
    events = [
        {"seq": 1, "at": 1, "kind": "research_plan",
         "payload": {"tasks": [{"entry_root": "pkg/core.py::parse::42"}]}},
        {"seq": 2, "at": 2, "kind": "agent_end", "payload": {"outcome": {
            "status": "submitted", "result": {"files_changed": ["native/src/lib.rs"], "notes": "private"}}}},
        {"seq": 3, "at": 3, "kind": "project_result", "payload": {"state": "paused"}},
        {"seq": 4, "at": 4, "kind": "project_result", "payload": {
            "state": "accepted", "output_hashes": {"pkg/core.py": "hash"},
            "verification": {"test": {"returncode": 0, "output": "private"}, "unknown": {}},
            "review": {"verdict": "approve"},
            "performance": {"process_pairs": 405, "native_calls_verified": True, "comparison": {
                "overall": {"speedup": 4, "reference_total_ns": 800, "candidate_total_ns": 200,
                            "speedup_ci95": [3, 5], "workload_count": 2},
            }},
        }},
    ]
    view = build_run_view({"state": "accepted"}, events, [])
    assert [row["evidence"] for row in view["timeline"]] == [
        {"target": "parse"},
        {"paths": ["native/src/lib.rs"]},
        {"state": "paused"},
        {"state": "accepted", "paths": ["pkg/core.py"], "verdict": "approve",
         "checks": [{"name": "test", "passed": True}, {"name": "native routing", "passed": True}]},
    ]
    assert {row["path"] for row in view["files"]} == {"native/src/lib.rs", "pkg/core.py"}
    assert [(row["command"], row["at_ms"]) for row in view["verification"]] == [
        ("test", 4000), ("native routing", 4000),
    ]
    assert "private" not in json.dumps(view)
    assert view["final"]["reference_total_ns"] == 800
    assert view["final"]["candidate_total_ns"] == 200
    assert view["final"]["speedup_ci95"] == [3, 5]
    assert view["final"]["process_pairs"] == 405


def test_replay_usage_projects_only_model_and_token_counts():
    events = [{"seq": 1, "at": 1, "kind": "usage", "payload": {
        "model": "deepseek-flash", "tokens": 38, "cost": 0.025,
        "usage": {"input_tokens": 15, "cache_read_input_tokens": 20, "output_tokens": 3,
                  "cache_creation_input_tokens": 0, "service_tier": "standard"},
    }}]
    event = build_run_view({}, events, [])["timeline"][0]
    assert event["cost_usd"] == 0.025
    assert event["evidence"] == {"model": "deepseek-flash", "usage": {
        "input_tokens": 15, "cache_read_input_tokens": 20, "output_tokens": 3,
        "cache_creation_input_tokens": 0,
    }}


def test_replay_tools_keep_edits_and_suite_counts_through_archive_compaction():
    from harness.runlog import tiered_event

    def tool(seq, name, value, failed=False):
        return {"seq": seq, "at": seq, "kind": "tool_result", "payload": {
            "name": name, "receipt": {"is_error": failed, "value": value},
        }}

    events = [
        tool(1, "patch_file", {"path": "candidate/lib.rs", "changed": True, "diff": "private"}),
        tool(2, "patch_file", {"path": "candidate/noop.rs", "changed": False}),
        tool(3, "patch_file", {"path": "candidate/failed.rs", "changed": True}, failed=True),
        tool(4, "run_cmd", {"executed": 175, "count": 186, "passed": True, "output": "private"}),
    ]
    stored = [tiered_event(event["kind"], event["payload"], seq=event["seq"], at=event["at"]) for event in events]
    for source in (events, stored):
        view = build_run_view({}, source, [])
        edits = [event["evidence"]["edit_path"] for event in view["timeline"] if "edit_path" in event["evidence"]]
        assert edits == ["candidate/lib.rs"]
        assert view["timeline"][3]["evidence"]["worker_test"] == {"executed": 175, "count": 186, "passed": True}
        assert "private" not in json.dumps(view)
    assert "private" not in json.dumps(stored)


def test_transcript_labels_show_message_roles_and_tool_counts_without_bodies():
    records = [
        ("message", {"message": {"role": "assistant", "content": "private"}}),
        ("message", {"message_role": "user"}),
        ("response", {"content_types": ["thinking", "tool_use", "tool_use"]}),
        ("tool_timing", {"name": "read_file", "elapsed_seconds": 0.5}),
        ("context_checkpoint", {"serialized_bytes": 1234, "summary": "private"}),
    ]
    events = [{"seq": i, "at": i, "kind": kind, "payload": payload}
              for i, (kind, payload) in enumerate(records)]
    timeline = build_run_view({}, events, [])["timeline"]
    assert [event["label"] for event in timeline] == [
        "message assistant", "message user", "requested 2 tool calls",
        "timed read_file", "context checkpoint · 1,234 bytes",
    ]
    assert "private" not in json.dumps(timeline)
