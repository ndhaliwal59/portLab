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
