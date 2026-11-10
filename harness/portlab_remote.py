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
    from .projects import load_project, prepare_project, resolve_project_environment
    from .project_workflow import profile_project
    from .config import load_config

    job = _job(job_id)
    result_path = job / "prepare-result.json"
    request = json.loads((job / "request.json").read_text())

    def profile(spec):
        worker_config_hash = None
        worker_config_file = request.get("worker_config_file")
        if worker_config_file:
            expected = "/var/lib/portlab/jobs/" + job_id + "/worker-config.toml"
            if worker_config_file != expected:
                raise ValueError("remote worker config path is outside the current job")
            config_path = Path(worker_config_file)
            if config_path.is_symlink() or not config_path.is_file():
                raise ValueError("remote worker config is missing or unsafe")
            load_config(config_path)
            worker_config_hash = hashlib.sha256(config_path.read_bytes()).hexdigest()
            if worker_config_hash != request.get("worker_config_hash"):
                raise ValueError("remote worker config does not match the pinned controller config")
        elif request.get("worker_config_hash") is not None:
            raise ValueError("pinned worker config is missing from the remote job")
        if not spec.environment_lock:
            spec = resolve_project_environment(spec.id, ROOT)
        report = profile_project(spec, load_config())
        run_id = None
        if report.get("passed"):
            from .project_workflow import create_project_run
            from .store import Store
            store = Store(ROOT / "runs")
            try:
                run_id = create_project_run(spec, store)
            finally:
                store.close()
        result = {"project_id": spec.id, "project": spec.metadata(),
                  "source_hash": spec.source_hash, "guide_hash": spec.guide_hash,
                  "worker_config_hash": worker_config_hash,
                  "profile": report, "run_id": run_id,
                  "state": "awaiting_guide" if report.get("passed") else "blocked"}
        _stage_guide(job, spec.id)
        dump(job / "remote-job.json", result)
        dump(result_path, result)
        return result

    if result_path.is_file():
        result = json.loads(result_path.read_text())
        spec = load_project(result["project_id"], ROOT)
        if not spec.environment_lock:
            result = profile(spec)
        else:
            if result.get("worker_config_hash") != request.get("worker_config_hash"):
                raise ValueError("remote worker config changed after project preparation")
            _stage_guide(job, result["project_id"])
        print(json.dumps(result, sort_keys=True))
        return result
    workload = Path(request["workload_file"]) if request.get("workload_file") else None
    adapter = Path(request["adapter_file"]) if request.get("adapter_file") else None
    spec = prepare_project(request["target"], version=request.get("version"),
                           workload=workload, adapter=adapter,
                           test_profile=request.get("test_profile"), root=ROOT)
    result = profile(spec)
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
        # The root launcher waits for this marker before deleting its staged
        # source credential. At this point systemd has copied the secret into
        # the unit's private credential directory and this worker has read it.
        ready = job / "credential-ready"
        ready.touch(mode=0o600, exist_ok=True)
        ready.chmod(0o600)
        approval_path = job / "guide-approval.json"
        if not approval_path.is_file():
            raise ValueError("the exact project guide has not been approved")
        approval = json.loads(approval_path.read_text())
        project = load_project(record["project_id"], ROOT)
        expected_approval = {
            "guide_hash": project.guide_hash,
            "source_hash": project.source_hash,
            "project_id": project.id,
            "configuration_hash": project.configuration_hash,
            "environment_lock_hash": (project.environment_lock or {}).get("sha256"),
            "workload_hash": project.workload_hash,
            "worker_config_hash": record.get("worker_config_hash"),
        }
        if any(approval.get(key) != value for key, value in expected_approval.items()):
            raise ValueError("cloud approval does not match the pinned project and guide")
        from .projects import approve_project_guide
        approve_project_guide(project.id, approval["reviewer"], ROOT)
        argv = []
        worker_config_hash = record.get("worker_config_hash")
        if worker_config_hash:
            config_path = job / "worker-config.toml"
            if (config_path.is_symlink() or not config_path.is_file() or
                    hashlib.sha256(config_path.read_bytes()).hexdigest() != worker_config_hash):
                raise ValueError("cloud worker config changed after preparation")
            argv.extend(["--config", str(config_path)])
        argv.extend(["accelerate", project.id, "--resume", run_id, "--live"])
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
    if exit_code and state not in {"accepted", "completed", "no_worthwhile_hotspot", "blocked"}:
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
            run = store.run(run_id)
            record["state"] = run["state"]
            events = store.events(run_id)
            last_event = events[-1] if events else None
            phase_event = next((event for event in reversed(events)
                                if event["kind"] == "project_phase"), None)
            record["progress"] = {
                "phase": ((phase_event or {}).get("payload", {}).get("phase") or
                          run.get("metadata", {}).get("phase") or run["state"]),
                "last_event_kind": last_event.get("kind") if last_event else None,
                "last_event_at": last_event.get("at") if last_event else None,
                "last_event_age_seconds": (max(0, time.time() - last_event["at"])
                    if last_event else None),
                "last_session": (last_event.get("payload", {}).get("session")
                    if last_event else None),
            }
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
    report_state = (run_summary.get("state") if isinstance(run_summary, dict)
                    and run_summary.get("state") else record.get("state"))
    from .report import project_speedup_summary
    dump(artifacts / "report.json", {"project": project.metadata(), "run": run_summary,
        "state": report_state, "worker_events": worker_events,
        "project_results": project_results,
        "speedup_summary": project_speedup_summary(project_results)})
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
    task_values = _worker_task_paths(worker_events, project_results)
    for index, task_value in enumerate(task_values):
        task_root = Path(task_value).resolve()
        if not task_root.is_relative_to(tasks_root) or not task_root.is_dir():
            raise ValueError("worker evidence path escaped the project task directory")
        worker_artifacts = artifacts / f"worker-{index}"
        worker_artifacts.mkdir(parents=True, exist_ok=True)
        for evidence_name in ("runs/bundle", "runs/controller"):
            source = task_root / evidence_name
            if source.is_dir():
                _copy_worker_evidence(source, worker_artifacts / evidence_name)
        _copy_declared_task_outputs(task_root, worker_artifacts)
    if report_state == "accepted":
        _copy_accepted_wheel(project_results, tasks_root, artifacts)
    bundle_path = artifacts / "project.bundle"
    subprocess.run(["git", "bundle", "create", str(bundle_path), "--all"],
                   cwd=project_root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    hashes = {}
    for path in sorted(artifacts.rglob("*")):
        if path.is_symlink():
            raise ValueError("cloud output contains a symbolic link")
        if path.is_file():
            hashes[path.relative_to(artifacts).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    result_state = report_state or "unknown"
    result = {"schema_version": 1, "job_id": job_id, "project_id": project.id,
              "run_id": run_id, "state": result_state,
              "worker_config_hash": record.get("worker_config_hash"), "files": hashes}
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


def _copy_accepted_wheel(project_results, tasks_root, artifacts):
    """Collect the exact assembled wheel bound to the accepted verification."""
    accepted = next((event.get("payload", {}) for event in reversed(project_results)
                     if event.get("payload", {}).get("accepted_commit")), None)
    if accepted is None:
        raise ValueError("accepted project has no recorded wheel verification")
    verification = accepted.get("verification", {}).get("wheel", {})
    wheel_value, digest = verification.get("final_wheel"), verification.get("final_wheel_sha256")
    task_value = accepted.get("task")
    if not isinstance(wheel_value, str) or not isinstance(task_value, str):
        raise ValueError("accepted project has no recorded final wheel path")
    task, wheel = Path(task_value), Path(wheel_value)
    if (not task.resolve().is_relative_to(Path(tasks_root).resolve()) or
            not wheel.resolve().is_relative_to(task.resolve()) or
            wheel.is_symlink() or not wheel.is_file() or wheel.suffix != ".whl"):
        raise ValueError("accepted wheel is missing or outside its worker task")
    if not digest or hashlib.sha256(wheel.read_bytes()).hexdigest() != digest:
        raise ValueError("accepted wheel differs from its verified artifact")
    destination = Path(artifacts) / "wheels" / wheel.name
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(wheel, destination)


def _copy_worker_evidence(source, destination):
    """Keep logs and reports while excluding large reusable build scratch."""
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns("sandbox"))


def _worker_task_paths(worker_events, project_results):
    """Find task roots in successful-worker and terminal-result events."""
    values = []
    for event in (*worker_events, *project_results):
        payload = event.get("payload", {})
        task = payload.get("task")
        if isinstance(task, str) and task not in values:
            values.append(task)
    return values


def _copy_declared_task_outputs(task_root, destination):
    """Copy only controller-recorded candidate outputs from a worker task."""
    task_record = task_root / "runs/controller/project-task.json"
    if not task_record.is_file() or task_record.is_symlink():
        return
    record = json.loads(task_record.read_text())
    outputs = record.get("declared_outputs", [])
    if not isinstance(outputs, list):
        raise ValueError("worker task declared outputs are malformed")
    for output in outputs:
        if not isinstance(output, str) or "\\" in output:
            raise ValueError("worker task declared output path is malformed")
        relative = Path(output)
        if relative.is_absolute() or not relative.parts or relative.parts[0] != "candidate" or any(
                part in {"", ".", ".."} for part in relative.parts):
            raise ValueError("worker task declared output escaped candidate scope")
        source = task_root / relative
        resolved = source.resolve()
        if not resolved.is_relative_to(task_root.resolve() / "candidate"):
            raise ValueError("worker task output path escaped candidate scope")
        if not source.is_file():
            continue
        if source.is_symlink():
            raise ValueError("worker task output is a symbolic link")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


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
