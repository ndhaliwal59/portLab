"""Upload a finished cloud run's logs to Postgres before the droplet is deleted."""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from .database_url import valid_database_url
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


def _log_documents(path, kind):
    """Keep the bounded summary row and lossless chunks for oversized logs."""
    document = _log_file(path)
    if document is None:
        return {}
    documents = {kind: document}
    if document["truncated"]:
        body = redact_bytes(Path(path).read_bytes()).decode(errors="replace")
        # Chunk text, not bytes, so UTF-8 characters survive reassembly.
        for index, start in enumerate(range(0, len(body), _LOG_LIMIT // 4)):
            chunk = body[start:start + _LOG_LIMIT // 4]
            encoded = chunk.encode()
            documents[f"{kind}.part-{index:06d}"] = {
                "body": chunk, "sha256": hashlib.sha256(encoded).hexdigest(),
                "bytes": len(encoded), "truncated": False}
    return documents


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
    logs.update(_log_documents(job / "activity.log", "activity"))
    if isinstance(run_id, str) and len(run_id) == 12 and set(run_id) <= set("0123456789abcdef"):
        logs.update(_log_documents(Path(root) / "runs" / run_id / "transcript.jsonl", "transcript"))
    logs.update(_log_documents(job / "artifacts" / "report.json", "report"))
    artifact_files = {
        "witnesses": "review-witness-receipts.json",
        "samples": "final-samples.json",
        "run_provenance": "run-provenance.json",
    }
    for kind, filename in artifact_files.items():
        candidates = sorted((job / "artifacts").glob("worker-*/runs/bundle/" + filename))
        if len(candidates) > 1:
            raise ValueError("single-worker archive has multiple " + filename)
        if candidates:
            logs.update(_log_documents(candidates[0], kind))
    for kind, filename in (("provenance", "source-manifest.json"), ("request", "request.json"),
                           ("worker_config", "worker-config.toml")):
        logs.update(_log_documents(job / filename, kind))
    inventory = {}
    for kind in list(logs):
        if ".part-" in kind:
            continue
        parts = sorted(key for key in logs if key.startswith(kind + ".part-"))
        body = "".join(logs[key]["body"] for key in parts) if parts else logs[kind]["body"]
        inventory[kind] = {"parts": len(parts), "bytes": len(body.encode()),
                           "sha256": hashlib.sha256(body.encode()).hexdigest()}
    required = {"activity", "report"} | ({"transcript", "witnesses", "samples", "run_provenance"} if state == "accepted" else set())
    body = json.dumps({"schema_version": 1, "job_id": job_id, "files": inventory,
                       "missing_evidence": sorted(required - inventory.keys())}, sort_keys=True)
    logs["archive-manifest"] = {"body": body, "sha256": hashlib.sha256(body.encode()).hexdigest(),
                                "bytes": len(body.encode()), "truncated": False}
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
        connection.execute("DELETE FROM portlab_logs WHERE job_id = %s AND kind LIKE %s",
                           (job_id, "%.part-%"))
        for kind, document in payload["logs"].items():
            connection.execute(_LOG_SQL, (
                payload["job_id"], kind, document["body"], document["sha256"],
                document["bytes"], document["truncated"]))
        connection.commit()
    return True


def download_finished_run(job_id, destination, *, connect=None):
    """Download database records, verify hashes, and reconstruct complete logs."""
    if not isinstance(job_id, str) or not re.fullmatch(r"[a-f0-9]{12}", job_id):
        raise ValueError("invalid cloud job ID")
    url = os.environ.get("DATABASE_URL", "")
    if not valid_database_url(url):
        raise ValueError("DATABASE_URL is required to download run logs")
    with (connect or _connect)(_with_ssl(url)) as connection:
        run = connection.execute(
            "SELECT job_id, project_id, run_id, target, state, finished_at, uploaded_at "
            "FROM portlab_runs WHERE job_id = %s", (job_id,)).fetchone()
        if run is None:
            raise ValueError("run has not been uploaded to the database")
        rows = connection.execute(
            "SELECT kind, body, sha256, bytes, truncated FROM portlab_logs "
            "WHERE job_id = %s ORDER BY kind", (job_id,)).fetchall()
    documents = {}
    for kind, body, digest, size, truncated in rows:
        encoded = body.encode()
        if len(encoded) != size or hashlib.sha256(encoded).hexdigest() != digest:
            raise ValueError("database log integrity check failed")
        documents[kind] = {"body": body, "sha256": digest, "bytes": size,
                           "truncated": truncated}
    archive = documents.get("archive-manifest")
    inventory = json.loads(archive["body"])["files"] if archive else None
    if inventory is not None and set(documents) != ({"archive-manifest"} | {
            key for kind, expected in inventory.items()
            for key in [kind, *[f"{kind}.part-{i:06d}" for i in range(expected["parts"])]]}):
        raise ValueError("database archive is incomplete or contains unexpected chunks")
    reconstructed = {}
    for kind, filename in (("activity", "activity.log"), ("transcript", "transcript.jsonl"),
                           ("report", "report.json"), ("witnesses", "review-witness-receipts.json"),
                           ("samples", "final-samples.json"), ("provenance", "source-manifest.json"),
                           ("request", "request.json"), ("worker_config", "worker-config.toml"),
                           ("run_provenance", "run-provenance.json")):
        document = documents.get(kind)
        if document is None:
            continue
        parts = sorted(key for key in documents if key.startswith(kind + ".part-"))
        if parts:
            expected = [f"{kind}.part-{index:06d}" for index in range(len(parts))]
            if parts != expected or any(documents[key]["truncated"] for key in parts):
                raise ValueError("database log chunks are incomplete")
            body = "".join(documents[key]["body"] for key in parts)
            if _clip(body.encode())[0] != document["body"]:
                raise ValueError("database log chunks do not match the stored tail")
        else:
            if document["truncated"]:
                raise ValueError("database log is truncated and has no complete chunks")
            body = document["body"]
        if inventory is not None:
            expected = inventory[kind]
            if len(body.encode()) != expected["bytes"] or hashlib.sha256(body.encode()).hexdigest() != expected["sha256"]:
                raise ValueError("database archive whole-file integrity check failed")
        reconstructed[filename] = body
    if not reconstructed:
        raise ValueError("database run has no logs")
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    for filename, body in reconstructed.items():
        (destination / filename).write_text(body, encoding="utf-8")
    metadata = dict(zip(("job_id", "project_id", "run_id", "target", "state",
                         "finished_at", "uploaded_at"), run))
    (destination / "database-records.json").write_text(
        json.dumps({"run": metadata, "logs": documents}, indent=2, default=str), encoding="utf-8")
    manifest = {**metadata, "archive_format": "manifest-v1" if inventory is not None else "legacy",
                "missing_evidence": json.loads(archive["body"]).get("missing_evidence", []) if archive else ["legacy coverage unknown"], "files": {name: {"bytes": len(body.encode()),
        "sha256": hashlib.sha256(body.encode()).hexdigest()} for name, body in reconstructed.items()}}
    (destination / "manifest.json").write_text(json.dumps(manifest, indent=2, default=str), encoding="utf-8")
    return {"job_id": job_id, "state": metadata["state"], "destination": str(destination.resolve()),
            "files": manifest["files"], "missing_evidence": manifest["missing_evidence"]}
