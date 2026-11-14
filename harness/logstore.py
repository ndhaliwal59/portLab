"""Upload a finished cloud run's logs to Postgres before the droplet is deleted."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from .runtime import ROOT, redact_bytes


_LOG_LIMIT = 1024 * 1024
_RUN_SQL = """
INSERT INTO portlab_runs (job_id, project_id, run_id, target, state, finished_at)
VALUES (%s, %s, %s, %s, %s, now())
ON CONFLICT (job_id) DO UPDATE SET
  project_id = EXCLUDED.project_id,
  run_id = EXCLUDED.run_id,
  target = EXCLUDED.target,
  state = EXCLUDED.state,
  finished_at = EXCLUDED.finished_at,
  uploaded_at = now()
"""
_LOG_SQL = """
INSERT INTO portlab_logs (job_id, kind, body, sha256, bytes, truncated)
VALUES (%s, %s, %s, %s, %s, %s)
ON CONFLICT (job_id, kind) DO UPDATE SET
  body = EXCLUDED.body,
  sha256 = EXCLUDED.sha256,
  bytes = EXCLUDED.bytes,
  truncated = EXCLUDED.truncated,
  uploaded_at = now()
"""
_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS portlab_runs (
      job_id TEXT PRIMARY KEY,
      project_id TEXT,
      run_id TEXT,
      target TEXT,
      state TEXT NOT NULL,
      finished_at TIMESTAMPTZ,
      uploaded_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS portlab_logs (
      job_id TEXT NOT NULL REFERENCES portlab_runs(job_id),
      kind TEXT NOT NULL,
      body TEXT NOT NULL,
      sha256 TEXT NOT NULL,
      bytes INTEGER NOT NULL,
      truncated BOOLEAN NOT NULL DEFAULT FALSE,
      uploaded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      PRIMARY KEY (job_id, kind)
    )
    """,
)


def valid_database_url(value):
    if not isinstance(value, str) or not value or len(value) > 16_000:
        return False
    if any(ord(char) < 33 or ord(char) > 126 for char in value):
        return False
    for prefix in ("postgresql://", "postgres://"):
        if value.startswith(prefix) and len(value) > len(prefix):
            return True
    return False


def database_url_from_credentials(directory=None):
    """Read the systemd database credential. Missing means upload is skipped."""
    if directory is None:
        directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if not directory:
        return ""
    path = Path(directory) / "database"
    if path.is_symlink() or not path.is_file():
        return ""
    value = path.read_text().strip()
    if not value:
        return ""
    if not valid_database_url(value):
        raise ValueError("systemd provided an invalid database credential")
    return value


def _with_ssl(url):
    if "sslmode=" in url:
        return url
    return url + ("&" if "?" in url else "?") + "sslmode=require"


def _connect(url):
    import psycopg
    return psycopg.connect(_with_ssl(url), connect_timeout=15)


def _read_json(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        return {}
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError("cloud log record must be a JSON object")
    return value


def _clip(data):
    redacted = redact_bytes(data)
    truncated = len(redacted) > _LOG_LIMIT
    if truncated:
        redacted = redacted[-_LOG_LIMIT:]
    text = redacted.decode(errors="replace")
    stored = text.encode()
    return text, hashlib.sha256(stored).hexdigest(), len(stored), truncated


def _log_file(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        return None
    body, digest, size, truncated = _clip(path.read_bytes())
    return {"body": body, "sha256": digest, "bytes": size, "truncated": truncated}


def collect_run_logs(job, job_id, *, state, root=ROOT):
    """Gather the finished run row and the log documents that exist on disk."""
    job = Path(job)
    record = _read_json(job / "remote-job.json")
    request = _read_json(job / "request.json")
    run_id = record.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        run_id = None
    project_id = record.get("project_id") if isinstance(record.get("project_id"), str) else None
    target = request.get("target") if isinstance(request.get("target"), str) else None
    if not isinstance(state, str) or not state.strip():
        state = "unknown"
    logs = {}
    activity = _log_file(job / "activity.log")
    if activity:
        logs["activity"] = activity
    if isinstance(run_id, str) and len(run_id) == 12 and set(run_id) <= set("0123456789abcdef"):
        transcript = _log_file(Path(root) / "runs" / run_id / "transcript.jsonl")
        if transcript:
            logs["transcript"] = transcript
    report = _log_file(job / "artifacts" / "report.json")
    if report:
        logs["report"] = report
    return {"job_id": job_id, "project_id": project_id, "run_id": run_id,
            "target": target, "state": state, "logs": logs}


def upload_finished_run(job, job_id, *, state, root=ROOT, connect=None):
    """Upsert the finished run. Return False when DATABASE_URL was not provisioned."""
    url = database_url_from_credentials()
    if not url:
        return False
    if not isinstance(job_id, str) or len(job_id) != 12 or set(job_id) > set("0123456789abcdef"):
        raise ValueError("invalid cloud job ID")
    payload = collect_run_logs(job, job_id, state=state, root=root)
    connection_factory = connect or _connect
    with connection_factory(_with_ssl(url)) as connection:
        for statement in _SCHEMA:
            connection.execute(statement)
        connection.execute(_RUN_SQL, (
            payload["job_id"], payload["project_id"], payload["run_id"],
            payload["target"], payload["state"]))
        for kind in ("activity", "transcript", "report"):
            document = payload["logs"].get(kind)
            if not document:
                continue
            connection.execute(_LOG_SQL, (
                payload["job_id"], kind, document["body"], document["sha256"],
                document["bytes"], document["truncated"]))
        connection.commit()
    return True
