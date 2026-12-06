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
    assert kinds == ["activity", "transcript", "report", "request", "archive-manifest"]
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
    assert kinds == ["transcript", "request", "archive-manifest"]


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


def test_oversized_log_chunks_preserve_full_redacted_unicode_text(monkeypatch, tmp_path):
    secret = "postgresql://portlab:secret@db.example/portlab"
    monkeypatch.setenv("DATABASE_URL", secret)
    body = ("start\n" + "界" * logstore._LOG_LIMIT + secret + "\nend\n").encode()
    job = _job(tmp_path, transcript=body)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(_credential(tmp_path)))
    connection = Connection()
    logstore.upload_finished_run(job, JOB_ID, state="accepted", root=tmp_path,
                                 connect=lambda _url: connection)
    chunks = [params for query, params in connection.statements
              if query.startswith("INSERT INTO portlab_logs") and params[1].startswith("transcript.part-")]
    assert "".join(params[2] for params in chunks) == redact_bytes(body).decode()
    assert all(params[4] <= logstore._LOG_LIMIT and not params[5] for params in chunks)
    assert all(params[3] == hashlib.sha256(params[2].encode()).hexdigest() for params in chunks)


class DownloadConnection(Connection):
    def __init__(self, rows):
        super().__init__()
        self.rows = rows

    def execute(self, query, params=None):
        self.query = query
        return self

    def fetchone(self):
        return (JOB_ID, "idna-3.20", RUN_ID, "idna", "accepted", None, None)

    def fetchall(self):
        return self.rows


def test_download_reconstructs_and_verifies_database_chunks(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", URL)
    job = _job(tmp_path, transcript=("begin\n" + "界" * logstore._LOG_LIMIT).encode())
    payload = logstore.collect_run_logs(job, JOB_ID, state="accepted", root=tmp_path)
    rows = [(kind, doc["body"], doc["sha256"], doc["bytes"], doc["truncated"])
            for kind, doc in payload["logs"].items()]
    output = tmp_path / "download"
    result = logstore.download_finished_run(JOB_ID, output,
        connect=lambda _url: DownloadConnection(rows))
    assert (output / "transcript.jsonl").read_bytes() == (tmp_path / "runs" / RUN_ID / "transcript.jsonl").read_bytes()
    assert result["state"] == "accepted"
    assert json.loads((output / "database-records.json").read_text())["run"]["job_id"] == JOB_ID


def test_download_rejects_corrupt_database_body(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", URL)
    with pytest.raises(ValueError, match="integrity"):
        logstore.download_finished_run(JOB_ID, tmp_path / "download",
            connect=lambda _url: DownloadConnection([("activity", "bad", "0" * 64, 3, False)]))
    assert not (tmp_path / "download").exists()


def test_download_rejects_truncated_log_without_chunks(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", URL)
    with pytest.raises(ValueError, match="truncated"):
        logstore.download_finished_run(JOB_ID, tmp_path / "download",
            connect=lambda _url: DownloadConnection([
                ("activity", "tail", hashlib.sha256(b"tail").hexdigest(), 4, True)]))


def test_download_rejects_a_missing_final_chunk(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", URL)
    job = _job(tmp_path, transcript=b"a" * logstore._LOG_LIMIT + b"end\n")
    documents = logstore.collect_run_logs(job, JOB_ID, state="accepted", root=tmp_path)["logs"]
    last = max(key for key in documents if key.startswith("transcript.part-"))
    rows = [(kind, doc["body"], doc["sha256"], doc["bytes"], doc["truncated"])
            for kind, doc in documents.items() if kind != last]
    with pytest.raises(ValueError, match="incomplete"):
        logstore.download_finished_run(JOB_ID, tmp_path / "download",
            connect=lambda _url: DownloadConnection(rows))


def test_complete_evidence_recovers_after_local_job_deletion(monkeypatch, tmp_path):
    import shutil
    monkeypatch.setenv('DATABASE_URL', URL)
    job = _job(tmp_path, transcript=b'x' * (logstore._LOG_LIMIT + 100), report=b'{}')
    bundle = job / 'artifacts/worker-0/runs/bundle'
    bundle.mkdir(parents=True)
    for name, body in [('review-witness-receipts.json', '{"receipts":[1]}'),
                       ('final-samples.json', '{"reference":[1],"candidate":[1]}'),
                       ('run-provenance.json', '{"harness":"pinned"}')]:
        (bundle / name).write_text(body)
    documents = logstore.collect_run_logs(job, JOB_ID, state='accepted', root=tmp_path)['logs']
    rows = [(k, v['body'], v['sha256'], v['bytes'], v['truncated']) for k, v in documents.items()]
    shutil.rmtree(job)
    shutil.rmtree(tmp_path / 'runs')
    out = tmp_path / 'recovered'
    result = logstore.download_finished_run(JOB_ID, out, connect=lambda _: DownloadConnection(rows))
    assert not result['missing_evidence']
    assert json.loads((out / 'review-witness-receipts.json').read_text())['receipts'] == [1]
    assert json.loads((out / 'final-samples.json').read_text())['candidate'] == [1]
    assert (out / 'transcript.jsonl').stat().st_size == logstore._LOG_LIMIT + 100
    # Missing even a valid, individually hashed part must invalidate the archive.
    without = [row for row in rows if row[0] != 'transcript.part-000000']
    with pytest.raises(ValueError, match='incomplete'):
        logstore.download_finished_run(JOB_ID, tmp_path / 'bad', connect=lambda _: DownloadConnection(without))
    assert not (tmp_path / 'bad').exists()


def test_archive_lifecycle_commits_independently_and_is_readable_after_upload_failure(monkeypatch, tmp_path):
    monkeypatch.setenv('CREDENTIALS_DIRECTORY', str(_credential(tmp_path)))
    monkeypatch.setenv('DATABASE_URL', URL)
    connection = Connection()
    attempt = 'a' * 32
    assert logstore.write_archive_status(JOB_ID, 'accepted', 'failed', attempt,
        error_type='ConnectionError', connect=lambda _: connection)
    assert connection.committed
    writes = [p for q, p in connection.statements if q.startswith('INSERT INTO portlab_archive_status')]
    assert writes == [(JOB_ID, attempt, 'accepted', 'failed', 'ConnectionError')]
    class ReadConnection(Connection):
        def execute(self, query, params=None):
            self.query = query
            return self
        def fetchone(self):
            return ('portlab_archive_status',) if 'to_regclass' in self.query else (attempt, 'accepted', 'failed', 'ConnectionError')
    detail = logstore.read_archive_status(JOB_ID, connect=lambda _: ReadConnection())
    assert detail['status'] == 'failed' and detail['workflow_status'] == 'accepted'
    assert URL not in json.dumps(detail)


def test_canceled_upload_cannot_commit_a_partial_archive(monkeypatch, tmp_path):
    import threading
    job = _job(tmp_path, report=b'{}')
    monkeypatch.setenv('CREDENTIALS_DIRECTORY', str(_credential(tmp_path)))
    canceled = threading.Event()
    class CanceledConnection(Connection):
        def execute(self, query, params=None):
            super().execute(query, params)
            if query.lstrip().startswith('INSERT INTO portlab_logs'):
                canceled.set()
    connection = CanceledConnection()
    with pytest.raises(TimeoutError, match='deadline'):
        logstore.upload_finished_run(job, JOB_ID, state='failed', root=tmp_path,
            connect=lambda _: connection, cancel_event=canceled)
    assert not connection.committed
