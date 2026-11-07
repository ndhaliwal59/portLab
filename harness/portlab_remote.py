"""Remote entrypoints for cloud intake and detached single-worker execution."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

from .runtime import ROOT, dump


JOB_ID_CHARS = set("0123456789abcdef")


def _job(job_id):
    if len(job_id) != 12 or not set(job_id) <= JOB_ID_CHARS:
        raise ValueError("invalid cloud job ID")
    path = Path("/var/lib/portlab/jobs") / job_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def _stage_guide(job, project_id):
    from .projects import load_project

    spec = load_project(project_id, ROOT)
    destination = job / "OPTIMIZING.md"
    shutil.copyfile(Path(spec.root) / spec.guide, destination)
    return destination


def prepare(job_id):
    from .projects import prepare_project
    from .project_workflow import profile_project
    from .config import load_config

    job = _job(job_id)
    result_path = job / "prepare-result.json"
    if result_path.is_file():
        result = json.loads(result_path.read_text())
        _stage_guide(job, result["project_id"])
        print(json.dumps(result, sort_keys=True))
        return result
    request = json.loads((job / "request.json").read_text())
    workload = Path(request["workload_file"]) if request.get("workload_file") else None
    adapter = Path(request["adapter_file"]) if request.get("adapter_file") else None
    spec = prepare_project(request["target"], version=request.get("version"),
                           workload=workload, adapter=adapter, root=ROOT)
    profile = profile_project(spec, load_config())
    run_id = None
    if profile.get("passed"):
        from .project_workflow import create_project_run
        from .store import Store
        store = Store(ROOT / "runs")
        try:
            run_id = create_project_run(spec, store)
        finally:
            store.close()
    result = {"project_id": spec.id, "project": spec.metadata(),
              "source_hash": spec.source_hash, "guide_hash": spec.guide_hash,
              "profile": profile, "run_id": run_id,
              "state": "awaiting_guide" if profile.get("passed") else "blocked"}
    _stage_guide(job, spec.id)
    dump(job / "remote-job.json", result)
    dump(result_path, result)
    print(json.dumps(result, sort_keys=True))
    return result


def execute(job_id, run_id, mode):
    from .cli import main
    from .projects import load_project

    job = _job(job_id)
    record = json.loads((job / "remote-job.json").read_text())
    if record.get("run_id") != run_id:
        raise ValueError("run ID does not match the prepared cloud job")
    # This executes inside the systemd unit whose activity `status()` reports.
    # Calling status here would mistake this worker's own unit for an already
    # running workflow and reject every launch. Consult persisted workflow
    # state instead; the launcher separately serializes unit creation.
    from .store import Store
    store = Store(ROOT / "runs")
    try:
        run_state = store.run(run_id)["state"]
    finally:
        store.close()
    if run_state == "running":
        raise RuntimeError("cannot resume a cloud run that is already running")
    if mode == "live":
        credential_dir = os.environ.get("CREDENTIALS_DIRECTORY")
        if not credential_dir:
            raise ValueError("systemd did not provide the DeepSeek credential")
        key_file = Path(credential_dir) / "deepseek"
        key = key_file.read_text().strip()
        if not key.startswith("sk-"):
            raise ValueError("systemd provided an invalid DeepSeek credential")
        os.environ["DEEPSEEK_API_KEY"] = key
        approval_path = job / "guide-approval.json"
        if not approval_path.is_file():
            raise ValueError("the exact project guide has not been approved")
        approval = json.loads(approval_path.read_text())
        project = load_project(record["project_id"], ROOT)
        if (approval.get("guide_hash"), approval.get("source_hash")) != \
                (project.guide_hash, project.source_hash):
            raise ValueError("cloud approval does not match the pinned project and guide")
        from .projects import approve_project_guide
        approve_project_guide(project.id, approval["reviewer"], ROOT)
        argv = ["accelerate", project.id, "--resume", run_id, "--live"]
    else:
        argv = ["profile-project", record["project_id"]]
    try:
        exit_code = main(argv)
    except Exception:
        record["state"], record["finished_at"] = "failed", time.time()
        dump(job / "remote-job.json", record)
        raise
    try:
        from .store import Store
        store = Store(ROOT / "runs")
        try:
            state = store.run(run_id)["state"]
        finally:
            store.close()
    except ValueError:
        state = "failed"
    if exit_code:
        state = "failed"
    record["state"], record["finished_at"], record["exit_code"] = state, time.time(), exit_code
    dump(job / "remote-job.json", record)
    return exit_code


def status(job_id, *, emit=True):
    from .store import Store

    job = _job(job_id)
    record = json.loads((job / "remote-job.json").read_text())
    run_id = record.get("run_id")
    if run_id:
        store = Store(ROOT / "runs")
        try:
            record["state"] = store.run(run_id)["state"]
        finally:
            store.close()
    unit = "portlab-job-" + job_id
    active = subprocess.run(["/usr/bin/systemctl", "is-active", unit],
        capture_output=True, text=True, timeout=10).stdout.strip()
    if active in {"active", "activating"}:
        record["state"] = "running"
    elif active == "failed" and record.get("state") not in {"accepted", "completed", "blocked"}:
        record["state"] = "failed"
    if emit:
        print(json.dumps(record, sort_keys=True))
    return record


def _collect(job_id):
    from .projects import load_project
    from .store import Store

    job = _job(job_id)
    record = json.loads((job / "remote-job.json").read_text())
    project = load_project(record["project_id"], ROOT)
    project_root = Path(project.root)
    artifacts = job / "artifacts"
    shutil.rmtree(artifacts, ignore_errors=True)
    artifacts.mkdir()
    store_path = ROOT / "runs/state.sqlite3"
    worker_events = []
    project_results = []
    run_summary = None
    if store_path.is_file():
        store = Store(ROOT / "runs")
        try:
            store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            if record.get("run_id"):
                worker_events = store.events(record["run_id"], "project_worker")
                project_results = store.events(record["run_id"], "project_result")
                run_summary = store.run(record["run_id"])
        finally:
            store.close()
        shutil.copyfile(store_path, artifacts / "state.sqlite3")
    dump(artifacts / "report.json", {"project": project.metadata(), "run": run_summary,
        "state": record.get("state"), "worker_events": worker_events,
        "project_results": project_results})
    project_evidence = project_root / "runs/bundle"
    if project_evidence.is_dir():
        shutil.copytree(project_evidence, artifacts / "project-evidence")
    for name in ("project.json", "source-lock.json", project.guide, "guide-approval.json"):
        source = project_root / name
        if source.is_file():
            shutil.copyfile(source, artifacts / name)
    run_id = record.get("run_id")
    run_dir = ROOT / "runs" / run_id if run_id else None
    if run_dir and run_dir.is_dir():
        shutil.copytree(run_dir, artifacts / "run")
    tasks_root = (ROOT / "runs/projects" / project.id / ".tasks").resolve()
    for index, event in enumerate(worker_events):
        task_value = event.get("payload", {}).get("task")
        if not isinstance(task_value, str):
            continue
        task_root = Path(task_value).resolve()
        if not task_root.is_relative_to(tasks_root) or not task_root.is_dir():
            raise ValueError("worker evidence path escaped the project task directory")
        worker_artifacts = artifacts / f"worker-{index}"
        worker_artifacts.mkdir(parents=True, exist_ok=True)
        for evidence_name in ("runs/bundle", "runs/controller"):
            source = task_root / evidence_name
            if source.is_dir():
                _copy_worker_evidence(source, worker_artifacts / evidence_name)
        wheels = list((task_root / "runs/sandbox/worker/wheelhouse").glob("*.whl"))
        for wheel in wheels:
            if wheel.is_file() and not wheel.is_symlink():
                destination = artifacts / "wheels" / wheel.name
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(wheel, destination)
    bundle_path = artifacts / "project.bundle"
    subprocess.run(["git", "bundle", "create", str(bundle_path), "--all"],
                   cwd=project_root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    hashes = {}
    for path in sorted(artifacts.rglob("*")):
        if path.is_symlink():
            raise ValueError("cloud output contains a symbolic link")
        if path.is_file():
            hashes[path.relative_to(artifacts).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    result_state = record.get("state", "unknown")
    result = {"schema_version": 1, "job_id": job_id, "project_id": project.id,
              "run_id": run_id, "state": result_state, "files": hashes}
    manifest_path = job / "artifacts.json"
    dump(manifest_path, result)
    archive = job / "artifacts.tar.gz"
    with tarfile.open(archive, "w:gz") as output:
        for name in sorted(hashes):
            output.add(artifacts / name, arcname=name, recursive=False)
    result["archive_sha256"] = hashlib.sha256(archive.read_bytes()).hexdigest()
    dump(manifest_path, result)
    print(json.dumps(result, sort_keys=True))
    return result


def _copy_worker_evidence(source, destination):
    """Keep logs and reports while excluding large reusable build scratch."""
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns("sandbox"))


def main(argv=None):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("prepare", "collect"):
        item = sub.add_parser(command); item.add_argument("job_id")
    status_parser = sub.add_parser("status"); status_parser.add_argument("job_id")
    execute_parser = sub.add_parser("execute")
    execute_parser.add_argument("job_id"); execute_parser.add_argument("run_id")
    execute_parser.add_argument("mode", choices=["live", "offline"])
    args = parser.parse_args(argv)
    if args.command == "prepare":
        prepare(args.job_id)
    elif args.command == "execute":
        raise SystemExit(execute(args.job_id, args.run_id, args.mode))
    elif args.command == "status":
        status(args.job_id)
    else:
        _collect(args.job_id)


if __name__ == "__main__":
    main()
