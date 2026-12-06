from pathlib import Path

from harness.store import Store


def test_state_database_can_live_outside_transcript_directory(tmp_path, monkeypatch):
    runs = tmp_path / "runs"
    external_db = tmp_path / "usb" / "state.sqlite3"
    monkeypatch.setenv("PORTLAB_STATE_DB", str(external_db))

    store = Store(runs)
    store.create("external-db", {"purpose": "test"})
    store.close()

    assert external_db.is_file()
    assert (runs / "external-db" / "transcript.jsonl").is_file()
    assert not (runs / "state.sqlite3").exists()

    reopened = Store(runs)
    assert reopened.run("external-db")["state"] == "created"
    reopened.close()


def test_worker_and_budget_reads_do_not_deserialize_unrelated_research_evidence(tmp_path):
    store = Store(tmp_path / "runs")
    store.create("run", {})
    store.event("run", "message", {"session": "writer", "message": {"role": "user", "content": "task"}})
    store.event("run", "reservation", {"session": "writer", "id": "request", "tokens": 3, "cost": .1})
    # Deliberately invalid JSON proves these queries filter at the database,
    # before parsing a potentially enormous profile/plan payload in Python.
    with store.db:
        store.db.execute("INSERT INTO events(run_id,kind,payload,at) VALUES(?,?,?,?)",
                         ("run", "research_plan", "not JSON", 1.0))
    assert [event["kind"] for event in store.session_events("run", "writer")] == ["message", "reservation"]
    assert [event["kind"] for event in store.budget_events("run")] == ["reservation"]
    assert store.events("run", ()) == []
    store.close()


def test_session_recovery_does_not_decode_other_workers_transcripts(tmp_path, monkeypatch):
    import harness.store as storage
    store = Store(tmp_path / "runs")
    store.create("run", {})
    store.event("run", "message", {"session": "other-worker", "message": "x" * 100000})
    store.event("run", "message", {"session": "writer", "message": "current task"})
    loads = storage.json.loads
    decoded = []
    def track(value):
        decoded.append(value)
        return loads(value)
    monkeypatch.setattr(storage.json, "loads", track)
    assert len(store.session_events("run", "writer")) == 1
    assert len(decoded) == 1 and "other-worker" not in decoded[0]
    store.close()


def test_session_recovery_keeps_controller_progress_receipts(tmp_path):
    store = Store(tmp_path / "runs")
    store.create("run", {})
    kinds = ["checkpoint", "verification_receipt", "review_receipt", "agent_progress"]
    for kind in kinds:
        store.event("run", kind, {"session": "writer", "detail": "retained evidence"})
    assert [e["kind"] for e in store.session_events("run", "writer")] == kinds
    store.close()
