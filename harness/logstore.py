"""Upload a finished cloud run's structured events and logs to Postgres.

The upload is deliberately boring: read local, already-redacted evidence, bound
each document, validate event order, then write one transaction per job. Raw log
text is clipped head+tail; JSON documents are compacted, never cut mid-structure.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile

from .database_url import valid_database_url
from .runtime import ROOT, dump, redact_bytes
from .runlog import (BLOB_LIMIT, BODY_KINDS, EVENTS_COMPACT_BYTES, JOB_BLOB_BUDGET,
                     MEDIUM_EVENT_LIMIT, MEDIUM_KINDS, SMALL_EVENT_LIMIT,
                     compact_payload, payload_bytes, redacted_json, tiered_event)

_LOG_LIMIT = 1024 * 1024
_TEXT_LIMIT = 1024 * 1024
_ACTIVITY_LIMIT = 4 * 1024 * 1024
_TRANSCRIPT_LIMIT = 16 * 1024 * 1024
_TRANSCRIPT_CLIP_LIMIT = 8 * 1024 * 1024
_T2_BLOB_LIMIT = 2 * 1024 * 1024
_MAX_ARTIFACT_EVENTS = 2000
_ARCHIVE_SCHEMA = """
CREATE TABLE IF NOT EXISTS portlab_archive_status (
  job_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL, workflow_status TEXT NOT NULL,
  status TEXT NOT NULL, error_type TEXT, updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""


def write_archive_status(job_id, workflow, status, attempt_id, *, error_type=None, connect=None):
    """A small separately committed record survives a failed artifact transaction."""
    url = database_url_from_credentials()
    if not url:
        return False
    if (not re.fullmatch(r'[a-f0-9]{12}', job_id) or not re.fullmatch(r'[a-f0-9]{32}', attempt_id) or
            status not in {'uploading', 'complete', 'incomplete', 'failed', 'timed_out', 'skipped'}):
        raise ValueError('invalid archive lifecycle record')
    if error_type is not None and not re.fullmatch(r'[A-Za-z0-9_.]{1,128}', error_type):
        raise ValueError('invalid archive error type')
    with (connect or _connect)(_with_ssl(url)) as connection:
        connection.execute("SET LOCAL statement_timeout = '5s'")
        connection.execute("SET LOCAL lock_timeout = '3s'")
        connection.execute(_ARCHIVE_SCHEMA)
        connection.execute("""INSERT INTO portlab_archive_status
            (job_id, attempt_id, workflow_status, status, error_type) VALUES (%s,%s,%s,%s,%s)
            ON CONFLICT (job_id) DO UPDATE SET attempt_id=EXCLUDED.attempt_id,
              workflow_status=EXCLUDED.workflow_status, status=EXCLUDED.status,
              error_type=EXCLUDED.error_type, updated_at=now()
            WHERE (EXCLUDED.status='uploading' AND portlab_archive_status.attempt_id<>EXCLUDED.attempt_id) OR
              (portlab_archive_status.attempt_id=EXCLUDED.attempt_id AND portlab_archive_status.status='uploading'
               AND EXCLUDED.status<>'uploading')
            """, (job_id, attempt_id, workflow, status, error_type))
        connection.commit()
    return True


def read_archive_status(job_id, *, connect=None):
    url = os.environ.get('DATABASE_URL', '')
    if not valid_database_url(url):
        return None
    with (connect or _connect)(_with_ssl(url)) as connection:
        connection.execute("SET LOCAL statement_timeout = '5s'")
        row = connection.execute("SELECT to_regclass('portlab_archive_status')").fetchone()
        if not row or row[0] is None:
            return None
        row = connection.execute("SELECT attempt_id, workflow_status, status, error_type FROM portlab_archive_status WHERE job_id=%s",
                                 (job_id,)).fetchone()
    return dict(zip(('attempt_id', 'workflow_status', 'status', 'error_type'), row)) if row else None


_RUN_SQL = """
INSERT INTO portlab_runs (
  job_id, project_id, run_id, target, state, finished_at, schema_version,
  project_name, version, source_hash, guide_hash, configuration_hash,
  workload_hash, started_at, duration_seconds, turns, tokens, cost_usd,
  accepted_commit, stop_reason, rounds, files_changed, environment)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
        %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (job_id) DO UPDATE SET
  project_id = EXCLUDED.project_id,
  run_id = EXCLUDED.run_id,
  target = EXCLUDED.target,
  state = EXCLUDED.state,
  finished_at = EXCLUDED.finished_at,
  schema_version = EXCLUDED.schema_version,
  project_name = EXCLUDED.project_name,
  version = EXCLUDED.version,
  source_hash = EXCLUDED.source_hash,
  guide_hash = EXCLUDED.guide_hash,
  configuration_hash = EXCLUDED.configuration_hash,
  workload_hash = EXCLUDED.workload_hash,
  started_at = EXCLUDED.started_at,
  duration_seconds = EXCLUDED.duration_seconds,
  turns = EXCLUDED.turns,
  tokens = EXCLUDED.tokens,
  cost_usd = EXCLUDED.cost_usd,
  accepted_commit = EXCLUDED.accepted_commit,
  stop_reason = EXCLUDED.stop_reason,
  rounds = EXCLUDED.rounds,
  files_changed = EXCLUDED.files_changed,
  environment = EXCLUDED.environment,
  uploaded_at = now()
"""
_LOG_SQL = """
INSERT INTO portlab_logs
  (job_id, kind, body, sha256, bytes, truncated, original_bytes, stored_bytes, clip_mode)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (job_id, kind) DO UPDATE SET
  body = EXCLUDED.body,
  sha256 = EXCLUDED.sha256,
  bytes = EXCLUDED.bytes,
  truncated = EXCLUDED.truncated,
  original_bytes = EXCLUDED.original_bytes,
  stored_bytes = EXCLUDED.stored_bytes,
  clip_mode = EXCLUDED.clip_mode,
  uploaded_at = now()
"""
_EVENT_SQL = """
INSERT INTO portlab_events
  (job_id, run_id, seq, at, kind, session, role, round, region_id,
   payload, payload_bytes, payload_ref)
VALUES (%s, %s, %s, to_timestamp(%s), %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (job_id, run_id, seq) DO UPDATE SET
  at = EXCLUDED.at,
  kind = EXCLUDED.kind,
  session = EXCLUDED.session,
  role = EXCLUDED.role,
  round = EXCLUDED.round,
  region_id = EXCLUDED.region_id,
  payload = EXCLUDED.payload,
  payload_bytes = EXCLUDED.payload_bytes,
  payload_ref = EXCLUDED.payload_ref
"""
_BLOB_SQL = """
INSERT INTO portlab_blobs (job_id, name, kind, sha256, bytes, body)
VALUES (%s, %s, %s, %s, %s, %s)
ON CONFLICT (job_id, name) DO UPDATE SET
  kind = EXCLUDED.kind,
  sha256 = EXCLUDED.sha256,
  bytes = EXCLUDED.bytes,
  body = EXCLUDED.body
"""
_ARTIFACT_SQL = """
INSERT INTO portlab_artifacts (job_id, path, kind, sha256, bytes, blob_name)
VALUES (%s, %s, %s, %s, %s, %s)
ON CONFLICT (job_id, path) DO UPDATE SET
  kind = EXCLUDED.kind,
  sha256 = EXCLUDED.sha256,
  bytes = EXCLUDED.bytes,
  blob_name = EXCLUDED.blob_name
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
    # Every column is its own valid statement, so this also migrates old rows.
    "ALTER TABLE portlab_runs ADD COLUMN IF NOT EXISTS schema_version INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE portlab_runs ADD COLUMN IF NOT EXISTS project_name TEXT",
    "ALTER TABLE portlab_runs ADD COLUMN IF NOT EXISTS version TEXT",
    "ALTER TABLE portlab_runs ADD COLUMN IF NOT EXISTS source_hash TEXT",
    "ALTER TABLE portlab_runs ADD COLUMN IF NOT EXISTS guide_hash TEXT",
    "ALTER TABLE portlab_runs ADD COLUMN IF NOT EXISTS configuration_hash TEXT",
    "ALTER TABLE portlab_runs ADD COLUMN IF NOT EXISTS workload_hash TEXT",
    "ALTER TABLE portlab_runs ADD COLUMN IF NOT EXISTS started_at TIMESTAMPTZ",
    "ALTER TABLE portlab_runs ADD COLUMN IF NOT EXISTS duration_seconds DOUBLE PRECISION",
    "ALTER TABLE portlab_runs ADD COLUMN IF NOT EXISTS turns INTEGER",
    "ALTER TABLE portlab_runs ADD COLUMN IF NOT EXISTS tokens BIGINT",
    "ALTER TABLE portlab_runs ADD COLUMN IF NOT EXISTS cost_usd NUMERIC",
    "ALTER TABLE portlab_runs ADD COLUMN IF NOT EXISTS accepted_commit TEXT",
    "ALTER TABLE portlab_runs ADD COLUMN IF NOT EXISTS stop_reason TEXT",
    "ALTER TABLE portlab_runs ADD COLUMN IF NOT EXISTS rounds INTEGER",
    "ALTER TABLE portlab_runs ADD COLUMN IF NOT EXISTS files_changed INTEGER",
    "ALTER TABLE portlab_runs ADD COLUMN IF NOT EXISTS environment JSONB",
    "ALTER TABLE portlab_logs ADD COLUMN IF NOT EXISTS original_bytes BIGINT NOT NULL DEFAULT 0",
    "ALTER TABLE portlab_logs ADD COLUMN IF NOT EXISTS stored_bytes BIGINT NOT NULL DEFAULT 0",
    "ALTER TABLE portlab_logs ADD COLUMN IF NOT EXISTS clip_mode TEXT NOT NULL DEFAULT 'none'",
    """
    CREATE TABLE IF NOT EXISTS portlab_events (
      job_id TEXT NOT NULL REFERENCES portlab_runs(job_id) ON DELETE CASCADE,
      run_id TEXT NOT NULL,
      seq BIGINT NOT NULL,
      at TIMESTAMPTZ NOT NULL,
      kind TEXT NOT NULL,
      session TEXT,
      role TEXT,
      round INTEGER,
      region_id TEXT,
      payload JSONB NOT NULL,
      payload_bytes INTEGER NOT NULL,
      payload_ref TEXT,
      PRIMARY KEY (job_id, run_id, seq)
    )
    """,
    "CREATE INDEX IF NOT EXISTS portlab_events_kind ON portlab_events(job_id, kind)",
    "CREATE INDEX IF NOT EXISTS portlab_events_at ON portlab_events(job_id, at)",
    """
    CREATE TABLE IF NOT EXISTS portlab_blobs (
      job_id TEXT NOT NULL,
      name TEXT NOT NULL,
      kind TEXT NOT NULL,
      sha256 TEXT NOT NULL,
      bytes BIGINT NOT NULL,
      body BYTEA NOT NULL,
      PRIMARY KEY (job_id, name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS portlab_artifacts (
      job_id TEXT NOT NULL,
      path TEXT NOT NULL,
      kind TEXT,
      sha256 TEXT NOT NULL,
      bytes BIGINT NOT NULL,
      blob_name TEXT,
      PRIMARY KEY (job_id, path)
    )
    """,
)


class EventSequenceError(ValueError):
    """The uploaded event stream is not one ordered run."""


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
    try:
        value = json.loads(path.read_text())
    except (ValueError, UnicodeDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _jsonb(value):
    try:
        from psycopg.types.json import Jsonb
    except ImportError:  # pragma: no cover - psycopg is a runtime dependency
        return value
    return Jsonb(value)


def _text_result(body: bytes, *, mode: str, original: int) -> dict:
    return {"body": body.decode("utf-8", errors="replace"),
            "sha256": hashlib.sha256(body).hexdigest(),
            "bytes": len(body), "truncated": mode != "none",
            "original_bytes": original, "stored_bytes": len(body),
            "clip_mode": mode}


def _clip_text(data: bytes, limit: int = _TEXT_LIMIT) -> dict:
    """Redact and keep both ends of oversized raw text."""
    redacted = redact_bytes(data)
    original = len(redacted)
    if original <= limit:
        return _text_result(redacted, mode="none", original=original)
    head_size = limit // 2
    tail_size = max(0, limit - head_size - 64)
    head = redacted[:head_size]
    tail = redacted[-tail_size:] if tail_size else b""
    omitted = max(0, original - len(head) - len(tail))
    body = head + f"\n...[{omitted} bytes omitted]...\n".encode() + tail
    while len(body) > limit and tail:
        tail = tail[1:]
        omitted += 1
        body = head + f"\n...[{omitted} bytes omitted]...\n".encode() + tail
    return _text_result(body, mode="head_tail", original=original)


def _compact_json_value(value, limit: int) -> dict:
    compact, _ = compact_payload(value, limit)
    body = redacted_json(compact).encode()
    if len(body) > limit:
        digest = hashlib.sha256(redacted_json(value).encode()).hexdigest()
        body = json.dumps({"compact": True, "sha256": digest,
                           "original_bytes": payload_bytes(value),
                           "keys": sorted(value)[:20] if isinstance(value, dict) else []},
                          sort_keys=True, separators=(",", ":")).encode()
    return _text_result(body, mode="compact", original=payload_bytes(value))


def _clip_json(data: bytes, limit: int = _LOG_LIMIT) -> dict:
    """Never leave a JSON document cut in half."""
    redacted = redact_bytes(data)
    original = len(redacted)
    if original <= limit:
        text = redacted.decode("utf-8", errors="replace")
        try:
            json.loads(text)
            return _text_result(text.encode(), mode="none", original=original)
        except ValueError:
            pass
    try:
        value = json.loads(redacted.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        digest = hashlib.sha256(redacted).hexdigest()
        body = json.dumps({"compact": True, "invalid_json": True,
                           "sha256": digest, "original_bytes": original},
                          sort_keys=True, separators=(",", ":")).encode()
        return _text_result(body, mode="compact", original=original)
    return _compact_json_value(value, limit)


def _clip(data: bytes) -> dict:
    """Backwards-compatible raw-text clip used by the activity log."""
    return _clip_text(data)


def _log_file(path: Path, kind: str | None = None) -> dict | None:
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        return None
    data = path.read_bytes()
    if kind == "report" or path.suffix.lower() == ".json":
        return _clip_json(data)
    if kind == "transcript":
        redacted = redact_bytes(data)
        if len(redacted) > _TRANSCRIPT_LIMIT:
            return _clip_text(data, _TRANSCRIPT_CLIP_LIMIT)
        return _text_result(redacted, mode="none", original=len(redacted))
    if kind == "activity":
        return _clip_text(data, _ACTIVITY_LIMIT)
    return _clip_text(data)


def _log_documents(path, kind, *, redact=True):
    """Return the bounded summary row plus lossless chunks for oversized text."""
    document = _log_file(Path(path), kind)
    if document is None:
        return {}
    documents = {kind: document}
    if document["original_bytes"] > _LOG_LIMIT:
        data = Path(path).read_bytes()
        text = (redact_bytes(data) if redact else data).decode("utf-8", errors="replace")
        chunk_size = _LOG_LIMIT // 4
        for index, start in enumerate(range(0, len(text), chunk_size)):
            chunk = text[start:start + chunk_size]
            encoded = chunk.encode()
            documents[f"{kind}.part-{index:06d}"] = {
                "body": chunk, "sha256": hashlib.sha256(encoded).hexdigest(),
                "bytes": len(encoded), "truncated": False,
                "original_bytes": len(encoded), "stored_bytes": len(encoded),
                "clip_mode": "none"}
    return documents


def _selected_run_id(record, run_ids):
    run_id = record.get("run_id")
    if isinstance(run_id, str) and run_id:
        return run_id
    if len(run_ids) == 1:
        return run_ids[0]
    if len(run_ids) > 1:
        raise EventSequenceError("job contains multiple runs; select a run_id before upload")
    return None


def _store_path(job: Path):
    for relative in ("collected/state.sqlite3", "artifacts/state.sqlite3",
                     "state.sqlite3", "collected/run/state.sqlite3"):
        path = job / relative
        if path.is_file() and not path.is_symlink():
            return path
    return None


def _query_store(path: Path):
    """Open a copy so a live WAL writer can never be observed halfway."""
    with tempfile.TemporaryDirectory(prefix="portlab-store-") as folder:
        copy = Path(folder) / "state.sqlite3"
        shutil.copyfile(path, copy)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(path) + suffix)
            if sidecar.is_file() and not sidecar.is_symlink():
                shutil.copyfile(sidecar, Path(str(copy) + suffix))
        connection = sqlite3.connect(copy)
        try:
            runs = [{"id": row[0], "state": row[1], "metadata": json.loads(row[2] or "{}"),
                     "created": row[3]}
                    for row in connection.execute("SELECT id,state,metadata,created FROM runs")]
            events = [{"seq": row[0], "run_id": row[1], "kind": row[2],
                       "payload": json.loads(row[3] or "{}"), "at": row[4]}
                      for row in connection.execute(
                          "SELECT seq,run_id,kind,payload,at FROM events ORDER BY seq")]
            return runs, events
        finally:
            connection.close()


def validate_events(events, run_id, *, run_created=None, skew_seconds=120):
    """Reject duplicate, decreasing, foreign, or impossibly old sequences."""
    previous = None
    for event in events:
        seq = event.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq <= 0:
            raise EventSequenceError("event seq must be a positive integer")
        if previous is not None and seq <= previous:
            raise EventSequenceError("event seq must be strictly increasing and unique")
        previous = seq
        if event.get("run_id") not in (None, run_id):
            raise EventSequenceError("event belongs to a different run")
        at = event.get("at")
        if run_created is not None and isinstance(at, (int, float)):
            if float(at) < float(run_created) - float(skew_seconds):
                raise EventSequenceError("event timestamp predates the run creation")
    return True


def _event_columns(event):
    payload = event.get("payload")
    if not isinstance(payload, dict):
        payload = {"value": payload}
    return (event.get("session") or payload.get("session"),
            event.get("role") or payload.get("role"),
            event.get("round") if isinstance(event.get("round"), int) else payload.get("round"),
            event.get("region_id") or payload.get("region_id"))


def _event_body(payload):
    """Extract a T2 body only so it can be uploaded as a bounded blob."""
    value = payload if isinstance(payload, dict) else {}
    content = value.get("content")
    message = value.get("message") if isinstance(value.get("message"), dict) else {}
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "".join(str(block.get("text", "")) for block in content
                       if isinstance(block, dict))
    elif isinstance(message.get("content"), str):
        text = message["content"]
    elif isinstance(message.get("content"), list):
        text = "".join(str(block.get("text", "")) for block in message["content"]
                       if isinstance(block, dict))
    else:
        text = ""
    return redact_bytes(text.encode()) if text else b""


def _tier_limit(kind):
    if kind in MEDIUM_KINDS:
        return MEDIUM_EVENT_LIMIT
    return SMALL_EVENT_LIMIT


def _artifact_kind(path: str) -> str:
    suffix = Path(path).suffix.lower()
    if suffix in {".patch", ".diff"}:
        return "patch"
    if suffix == ".json":
        return "json"
    if suffix in {".log", ".txt"}:
        return "log"
    if suffix in {".whl", ".tar", ".gz", ".zip", ".bundle"}:
        return "archive"
    return "file"


def _artifact_manifest(job: Path):
    """Index files from the job's artifact manifest and directory."""
    manifest = _read_json(job / "artifacts.json")
    hashes = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
    roots = [root for root in (job / "collected", job / "artifacts") if root.is_dir()]
    rows = {}
    for root in roots:
        for path in sorted(root.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(root).as_posix()
            if relative in rows:
                continue
            try:
                data = path.read_bytes()
            except OSError:
                continue
            digest = hashlib.sha256(data).hexdigest()
            expected = hashes.get(relative)
            if expected and expected != digest:
                continue
            rows[relative] = {"path": relative, "kind": _artifact_kind(relative),
                              "sha256": digest, "bytes": len(data),
                              "source": path}
    for relative, digest in sorted(hashes.items()):
        if relative in rows:
            continue
        rows[relative] = {"path": relative, "kind": _artifact_kind(relative),
                          "sha256": digest, "bytes": 0, "source": None}
    return rows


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
    if isinstance(run_id, str) and re.fullmatch(r"[a-f0-9]{12}", run_id):
        logs.update(_log_documents(Path(root) / "runs" / run_id / "transcript.jsonl",
                                   "transcript"))
    report_path = next((path for path in (job / "artifacts" / "report.json",
                                          job / "collected" / "report.json")
                        if path.is_file()), None)
    if report_path:
        logs.update(_log_documents(report_path, "report"))
    logs.update(_log_documents(job / "artifacts" / "usage-summary.json", "usage_summary"))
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
                           ("worker_config", "worker-config.toml"), ("recovery", "recovery.json"),
                           ("recovery_status", "recovery-status.json")):
        logs.update(_log_documents(job / filename, kind, redact=kind != "recovery"))
    inventory = {}
    for kind in list(logs):
        if ".part-" in kind:
            continue
        parts = sorted(key for key in logs if key.startswith(kind + ".part-"))
        body = "".join(logs[key]["body"] for key in parts) if parts else logs[kind]["body"]
        inventory[kind] = {"parts": len(parts), "bytes": len(body.encode()),
                           "sha256": hashlib.sha256(body.encode()).hexdigest()}
    required = {"activity", "report"} | ({"transcript", "witnesses", "samples", "run_provenance"}
                                          if state == "accepted" else set())
    body = json.dumps({"schema_version": 1, "job_id": job_id, "files": inventory,
                       "missing_evidence": sorted(required - inventory.keys())}, sort_keys=True)
    logs["archive-manifest"] = {
        "body": body, "sha256": hashlib.sha256(body.encode()).hexdigest(),
        "bytes": len(body.encode()), "truncated": False,
        "original_bytes": len(body.encode()), "stored_bytes": len(body.encode()),
        "clip_mode": "none"}
    dump(job / "archive-manifest.json", json.loads(body))
    return {"job_id": job_id, "project_id": project_id, "run_id": run_id,
            "target": target, "state": state, "logs": logs}


def collect_run_data(job, job_id, *, state, root=ROOT):
    """Collect logs, ordered events, artifact index, and bounded blobs."""
    base = collect_run_logs(job, job_id, state=state, root=root)
    job = Path(job)
    record = _read_json(job / "remote-job.json")
    store_path = _store_path(job)
    runs, raw_events = ([], []) if store_path is None else _query_store(store_path)
    run_id = base["run_id"] or _selected_run_id(record, [row["id"] for row in runs])
    if run_id is None:
        raw_events = []
    elif store_path is None:
        # Best-effort recovery from the mirror. The transcript may itself have
        # been clipped on an old upload; keep only complete JSONL records.
        raw_events = []
        for path in (job / "collected/run/transcript.jsonl",
                     Path(root) / "runs" / run_id / "transcript.jsonl"):
            if path.is_file() and not path.is_symlink():
                for index, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and isinstance(row.get("payload"), dict):
                        raw_events.append({"seq": row.get("seq") or index, "run_id": run_id,
                                           "kind": row.get("kind"),
                                           "payload": row["payload"],
                                           "at": row.get("at")})
                break
    if run_id is not None:
        validate_events(raw_events, run_id,
                        run_created=next((row["created"] for row in runs
                                          if row["id"] == run_id), None))
    selected = [event for event in raw_events if event.get("run_id") in (None, run_id)]
    warnings = []
    if run_id is None:
        warnings.append("no run id was found; logs and artifacts still upload")
    elif not selected and store_path is not None:
        raise EventSequenceError("job store has no events for the selected run")
    if run_id is not None and not selected:
        warnings.append("no event store or complete transcript was found")
    events = []
    blobs = []
    artifacts = []
    blob_total = 0
    total_bytes = 0
    for event in selected:
        kind = event["kind"]
        payload = event["payload"] if isinstance(event["payload"], dict) else {"value": event["payload"]}
        blob_name = None
        payload_ref = None
        if kind in BODY_KINDS:
            body = _event_body(payload)
            if (body and len(body) <= _T2_BLOB_LIMIT and
                    blob_total + len(body) <= JOB_BLOB_BUDGET):
                blob_name = f"event/{event['seq']}"
                blob_total += len(body)
                blobs.append({"name": blob_name, "kind": "body",
                              "sha256": hashlib.sha256(body).hexdigest(),
                              "bytes": len(body), "body": body})
        else:
            raw = redacted_json(payload).encode()
            if (len(raw) > _tier_limit(kind) and len(raw) <= BLOB_LIMIT and
                    blob_total + len(raw) <= JOB_BLOB_BUDGET):
                payload_ref = f"payload/{event['seq']}"
                blob_total += len(raw)
                blobs.append({"name": payload_ref, "kind": "payload",
                              "sha256": hashlib.sha256(raw).hexdigest(),
                              "bytes": len(raw), "body": raw})
        session, role, round_value, region_id = _event_columns(event)
        row = tiered_event(kind, payload, seq=event["seq"],
                           at=event["at"], session=session, role=role,
                           round=round_value, region_id=region_id)
        row["payload_ref"] = payload_ref
        if blob_name:
            row["payload"]["blob_name"] = blob_name
        total_bytes += row.get("payload_bytes", payload_bytes(row["payload"]))
        events.append(row)
    artifact_rows = _artifact_manifest(job)
    next_seq = max((row["seq"] for row in events), default=0) + 1
    end_at = max((row["at"] for row in events if isinstance(row["at"], (int, float))),
                 default=0) or None
    for relative, artifact in sorted(artifact_rows.items()):
        blob_name = None
        source = artifact.get("source")
        if (source is not None and artifact["bytes"] <= BLOB_LIMIT and
                blob_total + artifact["bytes"] <= JOB_BLOB_BUDGET and
                artifact["kind"] in {"patch", "json", "log"}):
            try:
                body = source.read_bytes()
            except OSError:
                body = None
            if body is not None and hashlib.sha256(body).hexdigest() == artifact["sha256"]:
                blob_name = "artifact/" + relative
                blob_total += len(body)
                blobs.append({"name": blob_name, "kind": artifact["kind"],
                              "sha256": artifact["sha256"], "bytes": len(body),
                              "body": body})
        artifacts.append({"path": relative, "kind": artifact["kind"],
                          "sha256": artifact["sha256"], "bytes": artifact["bytes"],
                          "blob_name": blob_name})
    for artifact in artifacts[:_MAX_ARTIFACT_EVENTS]:
        index_event = tiered_event("artifact_index", {
            "path": artifact["path"], "sha256": artifact["sha256"],
            "bytes": artifact["bytes"], "kind": artifact["kind"]},
            seq=next_seq, at=end_at, session=None, role=None, round=None,
            region_id=None)
        events.append(index_event)
        next_seq += 1
    if total_bytes > EVENTS_COMPACT_BYTES:
        warnings.append(f"event payloads exceed {EVENTS_COMPACT_BYTES} bytes and were compacted")
    elif total_bytes > 5 * 1024 * 1024:
        warnings.append("event payloads exceed the warning budget")
    log = base["logs"].get("report")
    report = {}
    if log:
        try:
            report = json.loads(log["body"])
        except ValueError:
            report = {}
    metadata = next((row["metadata"] for row in runs if row["id"] == run_id), {})
    run = _run_row(base, record, metadata if isinstance(metadata, dict) else {},
                   report if isinstance(report, dict) else {}, events, run_id)
    return {**base, "run": run, "events": events, "blobs": blobs,
            "artifacts": artifacts, "warnings": warnings}


def _run_row(base, record, metadata, report, events, run_id):
    project = report.get("project") if isinstance(report.get("project"), dict) else {}
    if not project and isinstance(record.get("project"), dict):
        project = record["project"]
    if not project and isinstance(metadata.get("project"), dict):
        project = metadata["project"]
    finished = next((e for e in reversed(events) if e["kind"] == "run_finished"), None)
    payload = (finished or {}).get("payload", {})
    usage = [e["payload"] for e in events if e["kind"] == "usage"]
    started = next((e["at"] for e in events if isinstance(e.get("at"), (int, float))), None)
    ended = next((e["at"] for e in reversed(events) if isinstance(e.get("at"), (int, float))), None)
    duration = payload.get("duration_seconds")
    if duration is None and started and ended:
        duration = max(0.0, float(ended) - float(started))
    return {
        "job_id": base["job_id"], "run_id": run_id,
        "project_id": base.get("project_id") or metadata.get("project_id"),
        "project_name": project.get("name") or metadata.get("name"),
        "version": project.get("version") or metadata.get("version"),
        "target": base.get("target") or project.get("target"),
        "state": base["state"],
        "source_hash": metadata.get("source_hash") or project.get("source_hash"),
        "guide_hash": metadata.get("guide_hash") or project.get("guide_hash"),
        "configuration_hash": metadata.get("configuration_hash"),
        "workload_hash": metadata.get("workload_hash"),
        "started_at": started,
        "finished_at": ended,
        "duration_seconds": duration,
        "turns": payload.get("turns", len([e for e in events if e["kind"] == "reservation"])),
        "tokens": payload.get("tokens", sum(int(row.get("tokens", 0) or 0) for row in usage)),
        "cost_usd": payload.get("cost_usd", round(sum(float(row.get("cost", 0) or 0)
                                                       for row in usage), 8)),
        "accepted_commit": payload.get("accepted_commit"),
        "stop_reason": payload.get("stop_reason"),
        "rounds": (payload.get("counts") or {}).get("rounds"),
        "files_changed": (payload.get("counts") or {}).get("files"),
        "environment": next((e["payload"] for e in events
                             if e["kind"] == "run_environment"), {}),
        "schema_version": 1,
    }


def _run_params(run):
    return (run["job_id"], run.get("project_id"), run.get("run_id"), run.get("target"),
            run["state"], run.get("finished_at"), run.get("schema_version", 1),
            run.get("project_name"), run.get("version"), run.get("source_hash"),
            run.get("guide_hash"), run.get("configuration_hash"), run.get("workload_hash"),
            run.get("started_at"), run.get("duration_seconds"), run.get("turns"),
            run.get("tokens"), run.get("cost_usd"), run.get("accepted_commit"),
            run.get("stop_reason"), run.get("rounds"), run.get("files_changed"),
            _jsonb(run.get("environment") or {}))


def _executemany(connection, query, rows):
    rows = list(rows)
    if hasattr(connection, "executemany"):
        connection.executemany(query, rows)
    else:
        for row in rows:
            connection.execute(query, row)


def upload_job(job, job_id, *, state, root=ROOT, connection=None, cancel_event=None):
    """Write one job's run row, events, blobs, artifacts, and logs."""
    if not isinstance(job_id, str) or not re.fullmatch(r"[a-f0-9]{12}", job_id):
        raise ValueError("invalid cloud job ID")
    payload = collect_run_data(job, job_id, state=state, root=root)
    for statement in _SCHEMA:
        connection.execute(statement)
    connection.execute(_RUN_SQL, _run_params(payload["run"]))
    if payload["events"] and payload["run"].get("run_id"):
        run_id = payload["run"].get("run_id")
        fallback_at = payload["run"].get("finished_at") or 0
        rows = [(job_id, run_id, event["seq"], event["at"] or fallback_at,
                 event["kind"], event["session"], event["role"], event["round"],
                 event["region_id"], _jsonb(event["payload"]),
                 event.get("payload_bytes") or payload_bytes(event["payload"]),
                 event.get("payload_ref"))
                for event in payload["events"]]
        _executemany(connection, _EVENT_SQL, rows)
    if payload["blobs"]:
        _executemany(connection, _BLOB_SQL, [
            (job_id, blob["name"], blob["kind"], blob["sha256"], blob["bytes"], blob["body"])
            for blob in payload["blobs"]])
    if payload["artifacts"]:
        _executemany(connection, _ARTIFACT_SQL, [
            (job_id, row["path"], row["kind"], row["sha256"], row["bytes"], row["blob_name"])
            for row in payload["artifacts"]])
    for kind, document in payload["logs"].items():
        if cancel_event is not None and cancel_event.is_set():
            raise TimeoutError("archive upload deadline expired before commit")
        connection.execute(_LOG_SQL, (
            job_id, kind, document["body"], document["sha256"], document["bytes"],
            document["truncated"], document["original_bytes"],
            document["stored_bytes"], document["clip_mode"]))
    if cancel_event is not None and cancel_event.is_set():
        raise TimeoutError("archive upload deadline expired before commit")
    connection.commit()
    return payload


def upload_finished_run(job, job_id, *, state, root=ROOT, connect=None, cancel_event=None):
    """Upsert the finished run. Return False when DATABASE_URL was not provisioned."""
    url = os.environ.get("DATABASE_URL", "").strip()
    if url and not valid_database_url(url):
        raise ValueError("DATABASE_URL is not a valid Postgres URL")
    if not url:
        url = database_url_from_credentials()
    if not url:
        return False
    connection_factory = connect or _connect
    with connection_factory(_with_ssl(url)) as connection:
        upload_job(job, job_id, state=state, root=root, connection=connection,
                   cancel_event=cancel_event)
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
            try:
                detail = read_archive_status(job_id, connect=connect)
            except Exception:
                detail = None
            if detail:
                raise ValueError('run archive status is ' + detail['status'] +
                    (': ' + detail['error_type'] if detail.get('error_type') else '') +
                    '; complete database logs are not available')
            raise ValueError("run has not been uploaded to the database")
        rows = connection.execute(
            "SELECT kind, body, sha256, bytes, truncated FROM portlab_logs "
            "WHERE job_id = %s ORDER BY kind", (job_id,)).fetchall()
    documents = {}
    for row in rows:
        kind, body, digest, size, truncated = row[:5]
        encoded = body.encode()
        if len(encoded) != size or hashlib.sha256(encoded).hexdigest() != digest:
            raise ValueError("database log integrity check failed")
        documents[kind] = {"body": body, "sha256": digest, "bytes": size,
                           "truncated": truncated}
    archive = documents.get("archive-manifest")
    inventory = json.loads(archive["body"])["files"] if archive else None
    reconstructed = {}
    for kind, filename in (("activity", "activity.log"), ("transcript", "transcript.jsonl"),
                           ("report", "report.json"), ("witnesses", "review-witness-receipts.json"),
                           ("samples", "final-samples.json"), ("provenance", "source-manifest.json"),
                           ("request", "request.json"), ("worker_config", "worker-config.toml"),
                           ("recovery", "recovery.json"), ("recovery_status", "recovery-status.json"),
                           ("run_provenance", "run-provenance.json"),
                           ("usage_summary", "usage-summary.json")):
        document = documents.get(kind)
        if document is None:
            continue
        parts = sorted(key for key in documents if key.startswith(kind + ".part-"))
        if parts:
            expected = [f"{kind}.part-{index:06d}" for index in range(len(parts))]
            if parts != expected or any(documents[key]["truncated"] for key in parts):
                raise ValueError("database log chunks are incomplete")
            body = "".join(documents[key]["body"] for key in parts)
        else:
            if document["truncated"]:
                raise ValueError("database log is truncated and has no complete chunks")
            body = document["body"]
        if inventory is not None:
            expected = inventory.get(kind)
            if expected is None:
                raise ValueError("database archive is incomplete or contains unexpected chunks")
            if len(parts) != expected.get("parts", 0):
                raise ValueError("database log chunks are incomplete")
            if (len(body.encode()) != expected["bytes"] or
                    hashlib.sha256(body.encode()).hexdigest() != expected["sha256"]):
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
    missing_evidence = (json.loads(archive["body"]).get("missing_evidence", [])
                        if archive else ["legacy coverage unknown"])
    manifest = {**metadata, "archive_format": "manifest-v1" if inventory is not None else "legacy",
                "missing_evidence": missing_evidence,
                "files": {name: {"bytes": len(body.encode()),
                                 "sha256": hashlib.sha256(body.encode()).hexdigest()}
                          for name, body in reconstructed.items()}}
    (destination / "manifest.json").write_text(json.dumps(manifest, indent=2, default=str),
                                               encoding="utf-8")
    return {"job_id": job_id, "state": metadata["state"],
            "destination": str(destination.resolve()),
            "archive_status": ("complete" if inventory is not None and not missing_evidence
                               else "incomplete" if inventory is not None else "legacy"),
            "files": manifest["files"], "missing_evidence": missing_evidence}
