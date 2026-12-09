import json
import sqlite3
from pathlib import Path

import pytest

from harness import backfill


JOB_ID = "abcdef012345"
RUN_ID = "123456abcdef"
URL = "postgresql://portlab:secret@db.example/portlab"


class Connection:
    def __init__(self):
        self.rows = {}
        self.statements = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, query, params=None):
        query = " ".join(query.split())
        self.statements.append((query, params))
        if query.startswith("INSERT INTO portlab_events"):
            self.rows[("event", params[0], params[1], params[2])] = params

    def executemany(self, query, rows):
        query = " ".join(query.split())
        for params in rows:
            self.execute(query, params)

    def commit(self):
        return None


def _job(tmp_path):
    job = tmp_path / "runs" / "cloud" / JOB_ID
    job.mkdir(parents=True)
    (job / "request.json").write_text(json.dumps({"target": "sqlparse"}))
    (job / "remote-job.json").write_text(json.dumps({
        "project_id": "sqlparse-1", "run_id": RUN_ID, "state": "accepted"}))
    database = job / "collected"
    database.mkdir()
    connection = sqlite3.connect(database / "state.sqlite3")
    connection.executescript("""
        CREATE TABLE runs(id TEXT PRIMARY KEY, state TEXT, metadata TEXT, created REAL);
        CREATE TABLE events(seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT,
                            kind TEXT, payload TEXT, at REAL);
    """)
    connection.execute("INSERT INTO runs VALUES(?,?,?,?)",
                       (RUN_ID, "accepted", json.dumps({"project_id": "sqlparse-1"}), 100.0))
    for offset, (kind, payload) in enumerate([
            ("run_environment", {"run_id": RUN_ID, "region": "nyc3"}),
            ("phase", {"phase": "research", "status": "start"}),
            ("run_finished", {"state": "accepted", "counts": {"files": 0}})]):
        connection.execute("INSERT INTO events(run_id,kind,payload,at) VALUES(?,?,?,?)",
                           (RUN_ID, kind, json.dumps(payload), 101.0 + offset))
    connection.commit()
    connection.close()
    return job


def test_backfill_uploads_every_collected_job_idempotently(tmp_path):
    _job(tmp_path)
    connection = Connection()
    summary = backfill.backfill(root=tmp_path / "runs/cloud", database_url=URL,
                                connect=lambda _url: connection)
    assert summary["skipped"] == 0
    assert summary["jobs"][0]["job_id"] == JOB_ID
    assert summary["events"] == 4
    assert len(connection.rows) == 4
    assert {row[4] for row in connection.rows.values()} == {
        "run_environment", "phase", "run_finished", "artifact_index"}

    again = backfill.backfill(root=tmp_path / "runs/cloud", database_url=URL,
                              connect=lambda _url: connection)
    assert again["skipped"] == 0
    assert len(connection.rows) == 4


def test_backfill_can_target_one_job_and_reports_skips(tmp_path):
    _job(tmp_path)
    other = tmp_path / "runs" / "cloud" / "ffffffffffff"
    other.mkdir()
    (other / "remote-job.json").write_text(json.dumps({"state": "failed"}))
    (other / "collected").mkdir()
    (other / "collected" / "state.sqlite3").write_text("not a database")
    connection = Connection()
    summary = backfill.backfill(root=tmp_path / "runs/cloud", job_id=JOB_ID,
                                database_url=URL, connect=lambda _url: connection)
    assert [row["job_id"] for row in summary["jobs"]] == [JOB_ID]
    summary = backfill.backfill(root=tmp_path / "runs/cloud", database_url=URL,
                                connect=lambda _url: connection)
    assert summary["skipped"] == 1
    assert summary["warnings"][0].startswith("ffffffffffff:")


def test_backfill_requires_a_database_url(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    _job(tmp_path)
    with pytest.raises(ValueError):
        backfill.backfill(root=tmp_path / "runs/cloud", database_url="")


def test_export_run_writes_a_runview_without_postgres(tmp_path):
    _job(tmp_path)
    out = tmp_path / "run.json"
    view = backfill.export_run(JOB_ID, root=tmp_path / "runs/cloud", out=out)
    assert view["run"]["run_id"] == RUN_ID
    assert json.loads(out.read_text())["run"]["state"] == "accepted"
    with pytest.raises(ValueError):
        backfill.export_run("ffffffffffff", root=tmp_path / "runs/cloud")
