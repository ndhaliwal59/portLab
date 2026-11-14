import hashlib
import json

import pytest

from harness import logstore
from harness.runtime import redact_bytes


JOB_ID = "abcdef012345"
RUN_ID = "123456abcdef"
URL = "postgresql://portlab:secret@db.example/portlab"


class Connection:
    def __init__(self):
        self.statements = []
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, query, params=None):
        self.statements.append((" ".join(query.split()), params))

    def commit(self):
        self.committed = True


def _job(tmp_path, *, activity=b"worker started\n", transcript=b"event\n", report=None):
    job = tmp_path / "job"
    job.mkdir()
    (job / "request.json").write_text(json.dumps({"target": "sqlparse"}))
    (job / "remote-job.json").write_text(json.dumps({
        "project_id": "sqlparse-1", "run_id": RUN_ID, "state": "awaiting_guide"}))
    (job / "activity.log").write_bytes(activity)
    run = tmp_path / "runs" / RUN_ID
    run.mkdir(parents=True)
    (run / "transcript.jsonl").write_bytes(transcript)
    if report is not None:
        artifact = job / "artifacts"
        artifact.mkdir()
        (artifact / "report.json").write_bytes(report)
    return job


def _credential(tmp_path, url=URL):
    secrets = tmp_path / "credentials"
    secrets.mkdir()
    (secrets / "database").write_text(url + "\n")
    return secrets


def test_upload_upserts_activity_transcript_and_report(monkeypatch, tmp_path):
    job = _job(tmp_path, report=b'{"state":"accepted"}\n')
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(_credential(tmp_path)))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    connection = Connection()
    seen = {}

    def connect(url):
        seen["url"] = url
        return connection

    assert logstore.upload_finished_run(job, JOB_ID, state="accepted", root=tmp_path, connect=connect)

    assert seen["url"] == URL + "?sslmode=require"
    assert connection.committed
    inserts = [item for item in connection.statements if item[0].startswith("INSERT")]
    assert inserts[0][1] == (JOB_ID, "sqlparse-1", RUN_ID, "sqlparse", "accepted")
    kinds = [params[1] for _query, params in inserts[1:]]
    assert kinds == ["activity", "transcript", "report"]
    activity = inserts[1][1]
    assert activity[2] == "worker started\n"
    assert activity[3] == hashlib.sha256(b"worker started\n").hexdigest()
    assert activity[4] == len(b"worker started\n")
    assert activity[5] is False
    assert all("ON CONFLICT" in query for query, _params in inserts)


def test_upload_keeps_an_existing_sslmode(monkeypatch, tmp_path):
    job = _job(tmp_path, report=b"")
    url = URL + "?sslmode=require"
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(_credential(tmp_path, url)))
    seen = {}

    def connect(database_url):
        seen["url"] = database_url
        return Connection()

    assert logstore.upload_finished_run(job, JOB_ID, state="accepted", root=tmp_path, connect=connect)
    assert seen["url"] == url


def test_upload_skips_when_the_database_credential_is_absent(monkeypatch, tmp_path):
    job = _job(tmp_path)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)

    def connect(_url):
        raise AssertionError("connected without a database credential")

    assert logstore.upload_finished_run(job, JOB_ID, state="accepted", root=tmp_path, connect=connect) is False


def test_upload_failure_does_not_report_success(monkeypatch, tmp_path):
    job = _job(tmp_path)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(_credential(tmp_path)))

    def connect(url):
        raise RuntimeError(url)

    with pytest.raises(RuntimeError):
        logstore.upload_finished_run(job, JOB_ID, state="accepted", root=tmp_path, connect=connect)


def test_upload_skips_symlink_logs_and_keeps_a_regular_transcript(monkeypatch, tmp_path):
    job = _job(tmp_path, transcript=b"event\n")
    (job / "activity.log").unlink()
    (job / "activity.log").symlink_to(job / "request.json")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(_credential(tmp_path)))
    connection = Connection()

    assert logstore.upload_finished_run(
        job, JOB_ID, state="failed", root=tmp_path, connect=lambda _url: connection)

    kinds = [params[1] for query, params in connection.statements if query.startswith("INSERT INTO portlab_logs")]
    assert kinds == ["transcript"]


def test_upload_redacts_and_keeps_the_last_mebibyte(monkeypatch, tmp_path):
    secret = "postgresql://portlab:secret@db.example/portlab"
    monkeypatch.setenv("DATABASE_URL", secret)
    body = b"x" * (logstore._LOG_LIMIT + 32) + secret.encode() + b"\n"
    job = _job(tmp_path, activity=body, transcript=b"event\n")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(_credential(tmp_path)))
    connection = Connection()

    assert logstore.upload_finished_run(
        job, JOB_ID, state="failed", root=tmp_path, connect=lambda _url: connection)

    activity = next(params for query, params in connection.statements
                    if query.startswith("INSERT INTO portlab_logs") and params[1] == "activity")
    assert secret not in activity[2]
    assert "[REDACTED]" in activity[2]
    assert activity[5] is True
    assert activity[4] == logstore._LOG_LIMIT
    assert activity[3] == hashlib.sha256(activity[2].encode()).hexdigest()
    assert redact_bytes(secret.encode()) == b"[REDACTED]"
