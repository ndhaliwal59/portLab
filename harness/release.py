"""Read downloaded benchmark release archives as dashboard runs.

A release directory is self-contained evidence: a model transcript, report,
raw activity logs, and the retained artifact files. This module turns that
layout into the same run row, events, artifacts, and logs the dashboard
already knows how to project. Nothing here writes to the release evidence.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import mimetypes
import re
import tarfile
from datetime import datetime, timezone
from pathlib import Path

from .runview import build_run_view

LOG_TAIL_BYTES = 512 * 1024
HASH_LIMIT = 32 * 1024 * 1024
_MISSING = object()


def _read_json(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _transcript_path(directory):
    for relative in ("transcript.jsonl", "artifacts/run/transcript.jsonl"):
        path = directory / relative
        if path.is_file() and not path.is_symlink():
            return path
    return None


def _extract_artifacts(directory):
    """Extract artifacts.tar.gz once when the run transcript lives inside it."""
    target = directory / "artifacts"
    if (target / "run/transcript.jsonl").is_file():
        return True
    archive = directory / "artifacts.tar.gz"
    if archive.is_symlink() or not archive.is_file():
        return False
    target.mkdir(exist_ok=True)
    with tarfile.open(archive, "r:gz") as bundle:
        bundle.extractall(target, filter="data")
    return True


def _iter_events(path):
    with Path(path).open(errors="replace") as handle:
        for index, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            event.setdefault("seq", index)
            payload = event.get("payload")
            if not isinstance(payload, dict):
                payload = {"value": payload}
                event["payload"] = payload
            yield event


def _events(directory):
    _extract_artifacts(directory)
    path = _transcript_path(directory)
    return [] if path is None else list(_iter_events(path))


def _accepted_event(events):
    for event in reversed(events):
        if event.get("kind") != "project_result":
            continue
        payload = event.get("payload") or {}
        if payload.get("state") == "accepted" or payload.get("accepted_commit"):
            return event
    return {}


def _accepted_result(events):
    return (_accepted_event(events) or {}).get("payload") or {}


def _first(events, kind):
    for event in events:
        if event.get("kind") == kind:
            return event.get("payload") or {}
    return {}


def _last_event_at(events):
    values = [float(event.get("at")) for event in events
              if isinstance(event.get("at"), (int, float))]
    return (min(values), max(values)) if values else (None, None)


def _iso(seconds):
    if seconds is None:
        return None
    return datetime.fromtimestamp(float(seconds), tz=timezone.utc).isoformat()


def _summary_metadata(directory):
    """Small JSON files carry identity without parsing a 100 MB transcript."""
    manifest = _read_json(directory / "manifest.json")
    result = _read_json(directory / "RESULT.json")
    audit = _read_json(directory / "acceptance-audit.json")
    request = _read_json(directory / "request.json") or _read_json(directory / "run-request.json")
    job_id = (result.get("job_id") or manifest.get("job_id") or audit.get("job_id") or
              request.get("job_id"))
    if not isinstance(job_id, str) or not re.fullmatch(r"[a-f0-9]{12}", job_id):
        job_id = None
    run_id = manifest.get("run_id") or audit.get("run_id")
    library = (result.get("library") or manifest.get("target") or audit.get("library") or
               request.get("target"))
    version = result.get("version") or manifest.get("version")
    return manifest, result, audit, request, job_id, run_id, library, version


def release_job_id(directory):
    """Stable dashboard identifier from metadata, then the directory name."""
    _manifest, _result, _audit, _request, job_id, _run_id, _library, _version = \
        _summary_metadata(directory)
    if job_id:
        return job_id
    readme = directory / "README.md"
    if readme.is_file():
        match = re.search(r"(?:Cloud job|job ID)[: ]+`?([a-f0-9]{12})`?",
                          readme.read_text(errors="replace"), re.IGNORECASE)
        if match:
            return match.group(1)
    match = re.search(r"([a-f0-9]{12})", directory.name)
    return match.group(1) if match else directory.name


def _report(directory):
    for relative in ("report.json", "artifacts/report.json",
                     "artifacts/worker-0/runs/bundle/report.json"):
        document = _read_json(directory / relative)
        if document:
            return document
    return {}


def _run_row(directory, events):
    manifest, result, audit, request, job_id, run_id, library, version = \
        _summary_metadata(directory)
    report = _report(directory)
    created = _first(events, "created")
    project = created.get("project") if isinstance(created.get("project"), dict) else {}
    project = project or (report.get("project") if isinstance(report.get("project"), dict) else {})
    accepted = _accepted_result(events)
    finished = _first(events, "run_finished") or {}
    state = (accepted.get("state") or manifest.get("state") or result.get("state") or
             audit.get("state") or report.get("state") or finished.get("state") or "accepted")
    started, ended = _last_event_at(events)
    usage = [event.get("payload") or {} for event in events if event.get("kind") == "usage"]
    reservations = [event for event in events if event.get("kind") == "reservation"]
    accepted_commit = (accepted.get("accepted_commit") or audit.get("accepted_commit") or
                       (result.get("accepted_commit")))
    output_hashes = accepted.get("output_hashes") if isinstance(accepted.get("output_hashes"), dict) else {}
    environment = _first(events, "run_environment")
    if not environment:
        environment = {
            "job_id": job_id, "run_id": run_id,
            "workflow": created.get("workflow"),
            "project": project.get("name"),
            "version": project.get("version"),
            "target": project.get("target") or library,
            "python": project.get("python"),
            "workload": {"hash": created.get("workload_hash")},
        }
    files_changed = len(output_hashes) if output_hashes else None
    return {
        "job_id": job_id,
        "run_id": run_id or job_id,
        "project_id": project.get("id") or created.get("project_id"),
        "project_name": project.get("name") or library,
        "version": project.get("version") or version,
        "target": project.get("target") or library or request.get("target"),
        "state": state,
        "stop_reason": accepted.get("stop_reason") or finished.get("stop_reason"),
        "source_hash": project.get("source_hash") or created.get("source_hash"),
        "guide_hash": project.get("guide_hash") or created.get("guide_hash"),
        "configuration_hash": (project.get("configuration_hash") or
                               created.get("configuration_hash")),
        "workload_hash": project.get("workload_hash") or created.get("workload_hash"),
        "started_at": started,
        "finished_at": ended,
        "duration_seconds": round(ended - started, 3) if started is not None else None,
        "turns": len(reservations) or None,
        "tokens": sum(int(row.get("tokens", 0) or 0) for row in usage) or None,
        "cost_usd": round(sum(float(row.get("cost", 0) or 0) for row in usage), 8) or None,
        "accepted_commit": accepted_commit,
        "rounds": None,
        "files_changed": files_changed,
        "environment": environment,
        "schema_version": 1,
    }


def _kind(path):
    name = path.name.lower()
    if name.endswith((".patch", ".diff")):
        return "patch"
    if name.endswith(".json") or name.endswith(".jsonl"):
        return "json"
    if name.endswith((".log", ".log.gz")):
        return "log"
    if name.endswith(".whl"):
        return "wheel"
    if name.endswith((".tar.gz", ".tgz", ".zip")):
        return "archive"
    if name.endswith((".md", ".txt", ".toml", ".yaml", ".yml")):
        return "text"
    return "artifact"


def _digest(path):
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size > HASH_LIMIT:
        return None
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _artifact_rows(directory):
    rows = []
    for path in sorted(Path(directory).rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        relative = path.relative_to(directory).as_posix()
        if relative.startswith("."):
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        rows.append({"path": relative, "sha256": _digest(path), "bytes": size,
                     "kind": _kind(path), "blob_name": None})
    return rows


def _tail(path, limit=LOG_TAIL_BYTES):
    if path.suffix == ".gz":
        buffer = bytearray()
        original = 0
        with gzip.open(path, "rb") as handle:
            while True:
                chunk = handle.read(256 * 1024)
                if not chunk:
                    break
                original += len(chunk)
                buffer.extend(chunk)
                if len(buffer) > limit * 2:
                    del buffer[:len(buffer) - limit]
        body = bytes(buffer[-limit:])
    else:
        original = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, original - limit))
            body = handle.read(limit)
    text = body.decode("utf-8", errors="replace")
    return {"kind": "", "body": text, "bytes": len(body),
            "truncated": original > len(body), "original_bytes": original,
            "stored_bytes": len(body),
            "clip_mode": "tail" if original > len(body) else "none"}


def _logs(directory, kind=None):
    rows = []
    activity = next((path for relative in
                     ("activity.log", "full-vm-activity.log.gz",
                      "laptop-vm-detail.log", "laptop-vm-detail.log.gz")
                     if (path := directory / relative).is_file() and not path.is_symlink()), None)
    if activity is not None and kind in (None, "activity"):
        row = _tail(activity)
        row["kind"] = "activity"
        rows.append(row)
    feed = next((path for relative in ("vm-feed.log", "laptop-vm-feed.log")
                 if (path := directory / relative).is_file() and not path.is_symlink()), None)
    if feed is not None and kind in (None, "vm_feed"):
        row = _tail(feed)
        row["kind"] = "vm_feed"
        rows.append(row)
    return rows


def discover(root):
    """Return release directories below ``root``, or ``root`` itself."""
    root = Path(root).resolve()
    def is_release(path):
        return any((path / relative).is_file() for relative in
                   ("transcript.jsonl", "artifacts/run/transcript.jsonl",
                    "artifacts.tar.gz", "RESULT.json", "manifest.json"))
    if is_release(root):
        return [root]
    return sorted(path for path in root.iterdir()
                  if path.is_dir() and is_release(path))


def load_release_run(directory, *, include_logs=True):
    """Parse one release directory into dashboard source data."""
    directory = Path(directory).resolve()
    events = _events(directory)
    run = _run_row(directory, events)
    artifacts = _artifact_rows(directory)
    accepted = _accepted_result(events)
    return {"run": run, "events": events, "artifacts": artifacts,
            "logs": _logs(directory) if include_logs else [], "directory": directory,
            "performance": accepted.get("performance") or {}}


class ReleaseSource:
    """Dashboard source over downloaded release evidence on disk."""

    def __init__(self, root):
        self.root = Path(root).resolve()
        self._directories = {}
        for directory in discover(self.root):
            self._directories[release_job_id(directory)] = directory
        if not self._directories:
            raise ValueError("no benchmark release directories were found")
        self._views = {}

    def _view(self, job_id):
        if job_id not in self._views:
            directory = self._directories.get(job_id)
            if directory is None:
                return None
            data = load_release_run(directory, include_logs=False)
            view = build_run_view(data["run"], data["events"], data["artifacts"])
            view["_directory"] = str(data["directory"])
            self._views[job_id] = view
        return self._views[job_id]

    def runs(self, limit=50, cursor=None):
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(cursor or 0))
        rows = []
        for job_id in self._directories:
            view = self._view(job_id)
            run = (view or {}).get("run", {})
            timeline = (view or {}).get("timeline") or []
            started = run.get("started_at")
            ended = (timeline[-1]["at_ms"] / 1000 if timeline else started)
            rows.append({
                "job_id": run.get("job_id"), "project_id": run.get("project_id"),
                "project_name": run.get("project"), "version": run.get("version"),
                "target": run.get("target"), "state": run.get("state"),
                "finished_at": _iso(ended) if ended else None,
                "started_at": _iso(started) if started else None,
                "duration_seconds": run.get("duration_seconds"),
                "turns": run.get("turns"), "tokens": run.get("tokens"),
                "cost_usd": run.get("cost_usd"), "rounds": run.get("rounds"),
                "files_changed": run.get("files_changed"),
                "stop_reason": run.get("stop_reason")})
        rows.sort(key=lambda row: (row.get("finished_at") or "", row.get("job_id") or ""),
                  reverse=True)
        page = rows[offset:offset + limit]
        return {"runs": page,
                "next_cursor": str(offset + limit) if len(rows) > offset + limit else None}

    def view(self, job_id):
        view = self._view(job_id)
        if view is None:
            return None
        return {key: value for key, value in view.items() if not key.startswith("_")}

    def events(self, job_id, after_seq=None):
        view = self._view(job_id) or {}
        rows = view.get("timeline") or []
        if after_seq is not None:
            rows = [row for row in rows if int(row.get("seq") or 0) > int(after_seq)]
        return rows

    def logs(self, job_id, kind=None):
        directory = self._directories.get(job_id)
        return _logs(directory, kind=kind) if directory else []

    def artifact(self, job_id, path):
        view = self._view(job_id)
        if view is None:
            raise FileNotFoundError("run not found")
        allowed = {row.get("path") for row in view.get("artifacts") or []}
        if path not in allowed:
            raise FileNotFoundError("artifact is not in the allowlist")
        root = Path(view["_directory"]).resolve()
        target = (root / path).resolve()
        if root not in target.parents or target.is_symlink() or not target.is_file():
            raise FileNotFoundError("artifact is not available")
        content_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
        if content_type.startswith("text/") or path.endswith(
                (".patch", ".diff", ".json", ".jsonl", ".log", ".md", ".toml")):
            content_type = "text/plain; charset=utf-8"
        else:
            content_type = "application/octet-stream"
        return target.read_bytes(), content_type
