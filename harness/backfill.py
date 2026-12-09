"""Idempotent local backfill and export for finished PortLab runs."""
from __future__ import annotations

import json
import os
from pathlib import Path

from .logstore import (collect_run_data, database_url_from_credentials,
                       upload_job, _connect, _with_ssl)
from .runview import build_run_view
from .runtime import ROOT, dump


def _job_state(job):
    for name in ("remote-job.json", "job.json", "artifacts.json"):
        path = Path(job) / name
        if path.is_symlink() or not path.is_file():
            continue
        try:
            record = json.loads(path.read_text())
        except (ValueError, UnicodeDecodeError):
            continue
        state = (record.get("state") or record.get("workflow_status")
                 or record.get("collection_status"))
        if isinstance(state, str) and state:
            return state
    return "unknown"


def _job_dirs(root, job_id=None):
    root = Path(root)
    if job_id:
        candidate = root / job_id
        return [candidate] if candidate.is_dir() else []
    if (root / "remote-job.json").is_file() or (root / "job.json").is_file():
        return [root]
    return sorted(path for path in root.iterdir()
                  if path.is_dir() and ((path / "remote-job.json").is_file()
                                        or (path / "job.json").is_file()))


def export_run(job_id, *, root=ROOT / "runs/cloud", out=None):
    """Project one local job to a RunView without touching Postgres."""
    matches = _job_dirs(root, job_id)
    if not matches:
        raise ValueError(f"no collected job found for {job_id}")
    job = matches[0]
    state = _job_state(job)
    data = collect_run_data(job, job_id, state=state, root=ROOT)
    view = build_run_view(data["run"], data["events"], data["artifacts"])
    if out:
        dump(Path(out), view)
    return view


def backfill(*, root=ROOT / "runs/cloud", job_id=None, connect=None,
             database_url=None):
    """Upload every finished local job, or one job, with a summary.

    ``connect`` and ``database_url`` are injectable so tests run offline.
    """
    url = database_url or os.environ.get("DATABASE_URL", "").strip()
    if not url:
        url = database_url_from_credentials()
    if not url:
        raise ValueError("backfill needs DATABASE_URL or a database credential")
    connection_factory = connect or _connect
    summary = {"jobs": [], "events": 0, "blobs": 0, "artifacts": 0,
               "logs": 0, "skipped": 0, "warnings": []}
    matches = _job_dirs(root, job_id)
    if not matches:
        raise ValueError("no collected jobs matched the backfill request")
    with connection_factory(_with_ssl(url)) as connection:
        for job in matches:
            identifier = job.name
            try:
                payload = upload_job(job, identifier, state=_job_state(job),
                                     root=ROOT, connection=connection)
            except Exception as error:
                summary["skipped"] += 1
                summary["warnings"].append(f"{identifier}: {type(error).__name__}: {error}")
                continue
            summary["events"] += len(payload["events"])
            summary["blobs"] += len(payload["blobs"])
            summary["artifacts"] += len(payload["artifacts"])
            summary["logs"] += len(payload["logs"])
            summary["warnings"].extend(payload.get("warnings") or [])
            summary["jobs"].append({"job_id": identifier,
                                    "run_id": payload["run"].get("run_id"),
                                    "state": payload["run"].get("state"),
                                    "events": len(payload["events"]),
                                    "artifacts": len(payload["artifacts"])})
    return summary
