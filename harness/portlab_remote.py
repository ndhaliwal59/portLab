"""Remote entrypoints for cloud intake and the VM-resident controller."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
import uuid
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .logstore import upload_finished_run
from .runtime import ROOT, _append_activity_log, dump, redact_bytes
from .vm_feed import feed_stamp, format_feed_line


JOB_ID_CHARS = set("0123456789abcdef")
_COMPLETED_WORKFLOW_STATES = {"accepted", "completed", "no_worthwhile_hotspot",
                              "ranked_search_exhausted", "search_exhausted", "discovery_complete",
                              "blocked", "interrupted", "paused", "checks_failed", "writer_failed",
                              "acceptance_stale", "implementation_review_incomplete",
                              "implementation_review_rejected", "performance_failed",
                              "final_performance_confirmation_failed", "cumulative_repair_limit", "cumulative_repair_stalled"}
_JOURNAL_CURSOR = re.compile(r"^[A-Za-z0-9_=;:+./-]{1,1024}$")
_BOOT_LOG = Path("/var/log/cloud-init-output.log")
_DO_API = "https://api.digitalocean.com/v2"
_PICKUP_GRACE_SECONDS = 120
# Full transcripts are uploaded in lossless chunks and can take longer than
# the former summary-only upload. Keep cleanup bounded while allowing them.
_LOG_UPLOAD_TIMEOUT_SECONDS = 300
_CONTROLLER_POLL_SECONDS = 5


@contextmanager
def _vm_activity(*, mirror=False, activity_path=None):
    """Expose worker command output while this remote process is alive.

    Foreground SSH sessions mirror stderr. The detached worker appends the same
    output to the job activity file, which the controller can read.
    """
    previous_flag = os.environ.get("PORTLAB_VM_LOG")
    previous_path = os.environ.get("PORTLAB_ACTIVITY_LOG")
    if mirror:
        os.environ["PORTLAB_VM_LOG"] = "1"
    if activity_path is not None:
        os.environ["PORTLAB_ACTIVITY_LOG"] = str(activity_path)
    try:
        yield
    finally:
        if previous_flag is None:
            os.environ.pop("PORTLAB_VM_LOG", None)
        else:
            os.environ["PORTLAB_VM_LOG"] = previous_flag
        if previous_path is None:
            os.environ.pop("PORTLAB_ACTIVITY_LOG", None)
        else:
            os.environ["PORTLAB_ACTIVITY_LOG"] = previous_path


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
    with _vm_activity(mirror=True):
        return _prepare_job(job_id)


def _prepare_job(job_id):
    from .projects import load_project, prepare_project, resolve_project_environment
    from .project_workflow import profile_project
    from .config import load_config

    job = _job(job_id)
    result_path = job / "prepare-result.json"
    request = json.loads((job / "request.json").read_text())
    if request.get("recovery_file") and not result_path.exists():
        from .recovery import restore
        recovery_path = job / "recovery-input.json"
        if (request["recovery_file"] != str(recovery_path) or recovery_path.is_symlink() or
                hashlib.sha256(recovery_path.read_bytes()).hexdigest() != request.get("recovery_sha256")):
            raise ValueError("recovery input is missing or does not match its pinned digest")
        # Fresh machines have the baked toolchain but not necessarily the
        # platform-specific private hook interpreter created by normal intake.
        # Create/validate it in the trusted controller, before the worker's
        # ProtectSystem=strict unit makes .toolchain read-only.
        from .project_build import hook_python
        hook_python()
        return restore(recovery_path, job, root=ROOT, continuation=request.get('continuation'))
    workflow = request.get("workflow")
    targets = None
    target_digest = request.get("target_workload_hash")
    if workflow not in {None, "cumulative-v1"}:
        raise ValueError("unknown project acceleration workflow")
    if request.get("target_workload_file") is not None or target_digest is not None:
        from .cumulative import read_targets
        path = job / "target-workload.json"
        if workflow != "cumulative-v1" or request.get("target_workload_file") != str(path):
            raise ValueError("target workload path is outside the current cumulative job")
        targets, digest = read_targets(path)
        if digest != target_digest:
            raise ValueError("remote target workload does not match the pinned digest")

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
        if not getattr(spec, "workload", None) and targets is not None:
            # An explicitly supplied cumulative target is itself a valid
            # installed-wheel workload. Some libraries (including Construct)
            # have tests whose calls cannot be recovered as literal module
            # functions, so requiring derived test calls here would block the
            # target before cumulative discovery can qualify it.
            from .projects import configure_project
            spec = configure_project(spec.id, root=ROOT,
                                     workload=job / "target-workload.json")
        if not getattr(spec, "workload", None):
            from .projects import freeze_derived_workload
            from .project_workloads import WorkloadSourceError
            from .project_build import BuildBlocker
            try:
                spec = freeze_derived_workload(spec)
            except (WorkloadSourceError, BuildBlocker) as error:
                result = {"project_id": spec.id, "project": spec.metadata(),
                          "source_hash": spec.source_hash, "guide_hash": spec.guide_hash,
                          "worker_config_hash": worker_config_hash,
                          "profile": {"passed": False, "blocker": error.blocker},
                          "run_id": None, "state": "blocked"}
                if workflow:
                    result.update(workflow=workflow, target_workload_hash=target_digest)
                _stage_guide(job, spec.id)
                dump(job / "remote-job.json", result)
                dump(result_path, result)
                return result
        report = profile_project(spec, load_config(config_path) if worker_config_file else load_config())
        run_id = None
        if report.get("passed"):
            from .project_workflow import create_project_run
            from .store import Store
            store = Store(ROOT / "runs")
            try:
                run_id = create_project_run(spec, store,
                    stop_after_discovery=bool(request.get("stop_after_discovery")),
                    **({"workflow": workflow, "targets": targets, "target_digest": target_digest}
                       if workflow else {}))
            finally:
                store.close()
        result = {"project_id": spec.id, "project": spec.metadata(),
                  "source_hash": spec.source_hash, "guide_hash": spec.guide_hash,
                  "worker_config_hash": worker_config_hash,
                  "profile": report, "run_id": run_id,
                  "state": "awaiting_guide" if report.get("passed") else "blocked"}
        if workflow:
            result.update(workflow=workflow, target_workload_hash=target_digest)
        _stage_guide(job, spec.id)
        dump(job / "remote-job.json", result)
        dump(result_path, result)
        return result

    if result_path.is_file():
        result = json.loads(result_path.read_text())
        if result.get("workflow") != workflow or result.get("target_workload_hash") != target_digest:
            raise ValueError("workflow or target workload changed after project preparation")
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
    activity = _job(job_id) / "activity.log"
    _note_activity(activity, "worker process started")
    with _vm_activity(activity_path=activity):
        try:
            return _execute_job(job_id, run_id, mode)
        except KeyboardInterrupt as error:
            _append_activity_log(str(activity), redact_bytes(traceback.format_exc().encode()))
            record_path = _job(job_id) / "remote-job.json"
            phase = "unknown"
            try:
                from .store import Store
                store = Store(ROOT / "runs")
                try:
                    run = store.run(run_id)
                    phase_events = store.events(run_id, "project_phase")
                    phase = (phase_events[-1]["payload"].get("phase") if phase_events
                             else run["metadata"].get("phase", phase))
                    detail = redact_bytes(str(error)[:300].encode()).decode("utf-8", "replace")
                    store.event(run_id, "run_interrupted", {"last_phase": phase,
                        "reason": "KeyboardInterrupt", "reason_detail": detail})
                    store.state(run_id, "interrupted")
                finally:
                    store.close()
                record = json.loads(record_path.read_text())
                if record.get("run_id") == run_id:
                    record.update(state="interrupted", last_phase=phase,
                                  failure_reason="KeyboardInterrupt: " + detail,
                                  finished_at=time.time(), exit_code=130)
                    dump(record_path, record)
            except (OSError, ValueError, TypeError):
                pass
            raise
        except BaseException:
            _append_activity_log(str(activity), redact_bytes(traceback.format_exc().encode()))
            # A failure before main() (for example, missing launch credentials)
            # must survive systemd --collect removing the failed transient unit.
            # Otherwise the supervisor can mistake an idle VM for a live run.
            record_path = _job(job_id) / "remote-job.json"
            try:
                from .store import Store
                store = Store(ROOT / "runs")
                try:
                    run = store.run(run_id)
                    phase_events = store.events(run_id, "project_phase")
                    phase = (phase_events[-1]["payload"].get("phase") if phase_events
                             else run["metadata"].get("phase", "unknown"))
                    reason = redact_bytes((type(sys.exc_info()[1]).__name__ + ": " +
                        str(sys.exc_info()[1])[:300]).encode()).decode("utf-8", "replace")
                    store.event(run_id, "run_failed", {"last_phase": phase,
                        "reason": reason})
                    store.state(run_id, "failed")
                finally:
                    store.close()
                record = json.loads(record_path.read_text())
                if record.get("run_id") == run_id:
                    record.update(state="failed", last_phase=phase,
                        failure_reason=reason, finished_at=time.time(), exit_code=1)
                    dump(record_path, record)
            except (OSError, ValueError, TypeError):
                pass
            raise


def _execute_job(job_id, run_id, mode):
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
        exit_code = main(argv, raise_errors=True)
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
    if exit_code and state not in _COMPLETED_WORKFLOW_STATES:
        state = "failed"
    record["state"], record["finished_at"], record["exit_code"] = state, time.time(), exit_code
    dump(job / "remote-job.json", record)
    return exit_code


def status(job_id, *, emit=True, worker_expected=False):
    from .store import Store

    job = _job(job_id)
    record_path = job / "remote-job.json"
    if not record_path.is_file() or record_path.is_symlink():
        # Prepare creates this file only after the reference suite finishes.
        # A poll during bootstrap or prepare is not a worker failure.
        record = {"ready": False, "state": "preparing"}
        if emit:
            print(json.dumps(record, sort_keys=True))
        return record
    record = json.loads(record_path.read_text())
    persisted_state = record.get("state")
    run_id = record.get("run_id")
    if run_id:
        store = Store(ROOT / "runs")
        try:
            run = store.run(run_id)
            record["state"] = run["state"]
            events = store.events(run_id, ("project_phase", "message", "agent_end",
                                           "tool_result", "state", "run_failed", "run_interrupted"))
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
    elif record.get("state") not in _COMPLETED_WORKFLOW_STATES and (
            active == "failed" or persisted_state == "failed" or
            (worker_expected and active in {"inactive", "unknown"}) or
            (record.get("finished_at") is not None and record.get("exit_code") not in {None, 0})):
        # systemd-run --collect removes exited units. The last workflow phase
        # must not hide a durable process failure once is-active says unknown.
        record["state"] = "failed"
        if worker_expected and not record.get("finished_at"):
            # SIGKILL/OOM cannot execute Python's exception handler, and
            # systemd --collect may already have discarded the failed unit.
            # The supervisor knows it successfully launched this worker.
            reason = "worker service exited without a terminal workflow receipt (" + active + ")"
            record.update(last_phase=(record.get("progress") or {}).get("phase", "unknown"),
                          failure_reason=reason, finished_at=time.time())
            if run_id:
                store = Store(ROOT / "runs")
                try:
                    store.event(run_id, "run_failed", {"last_phase": record["last_phase"],
                        "reason": reason, "systemd_state": active})
                    store.state(run_id, "failed")
                finally:
                    store.close()
            dump(record_path, record)
    if record.get('state') in _COMPLETED_WORKFLOW_STATES | {'failed'}:
        progress = dict(record.get('progress') or {})
        progress['last_workflow_phase'] = progress.get('phase')
        progress.update(phase=record['state'], terminal=True)
        record['progress'] = progress
    if emit:
        print(json.dumps(record, sort_keys=True))
    return record


def _stamp(at):
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(at)))
    except (TypeError, ValueError, OverflowError, OSError):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _redact_line(text):
    return redact_bytes(str(text).encode(errors="replace")).decode(errors="replace")


def _read_boot_log(path=_BOOT_LOG, limit=32_000):
    if path.is_symlink() or not path.is_file():
        return "", False
    try:
        data = path.read_bytes()[-limit:]
    except OSError:
        return "", False
    return _redact_line(data.decode(errors="replace")), True


def _journal_lines(job_id, after_cursor):
    if after_cursor and not _JOURNAL_CURSOR.fullmatch(after_cursor):
        raise ValueError("invalid journal cursor")
    unit = "portlab-job-" + job_id
    argv = ["/usr/bin/journalctl", "-u", unit, "-o", "json", "--no-pager", "-q", "-n", "200"]
    if after_cursor:
        argv[1:1] = ["--after-cursor", after_cursor]
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as error:
        return [], after_cursor, type(error).__name__
    lines = []
    cursor = after_cursor
    for raw in result.stdout.splitlines():
        if not raw.strip():
            continue
        try:
            item = json.loads(raw)
        except json.JSONDecodeError:
            continue
        message = item.get("MESSAGE", "")
        if not isinstance(message, str):
            message = json.dumps(message, sort_keys=True)
        stamp = _stamp(int(item["__REALTIME_TIMESTAMP"]) / 1_000_000) if str(
            item.get("__REALTIME_TIMESTAMP", "")).isdigit() else _stamp(None)
        for line in _redact_line(message).splitlines() or [""]:
            lines.append(f"{stamp} journal {line}")
        found = item.get("__CURSOR")
        if isinstance(found, str) and _JOURNAL_CURSOR.fullmatch(found):
            cursor = found
    error = None if result.returncode == 0 or lines else (result.stderr or "")[-200:]
    return lines[:200], cursor, _redact_line(error) if error else None


def _read_activity(job, offset, limit=200_000):
    if not isinstance(offset, int) or offset < 0:
        raise ValueError("invalid activity offset")
    path = job / "activity.log"
    if path.is_symlink() or not path.is_file():
        return "", offset
    try:
        size = path.stat().st_size
        if offset > size:
            offset = 0
        with path.open("rb") as handle:
            handle.seek(offset)
            piece = handle.read(limit)
    except OSError:
        return "", offset
    return _redact_line(piece.decode(errors="replace")), offset + len(piece)


def logs(job_id, *, after_seq=0, after_cursor="", activity_offset=0, include_boot=False, emit=True):
    """Return a readable feed plus detail buffers for the local VM log files."""
    if not isinstance(after_seq, int) or after_seq < 0:
        raise ValueError("invalid event cursor")
    job = _job(job_id)
    record = {}
    remote_job = job / "remote-job.json"
    if remote_job.is_file() and not remote_job.is_symlink():
        record = json.loads(remote_job.read_text())
    detail_parts = []
    feed = []
    run_id = record.get("run_id")
    if run_id:
        from .store import Store
        store = Store(ROOT / "runs")
        try:
            fresh = [event for event in store.events(run_id) if event["seq"] > after_seq][:50]
        finally:
            store.close()
        for event in fresh:
            stamp = feed_stamp(event.get("at"))
            text = _redact_line(json.dumps(event, sort_keys=True))
            if len(text) > 64_000:
                text = text[:64_000] + "...[truncated]"
            detail_parts.append(f"{stamp} event {text}\n")
            try:
                line = format_feed_line(event)
            except (AttributeError, TypeError, ValueError):
                line = None
            if line:
                feed.append(f"{stamp} {line}\n")
        if fresh:
            after_seq = fresh[-1]["seq"]
    journal, cursor, journal_error = _journal_lines(job_id, after_cursor)
    detail_parts.extend(line + "\n" for line in journal)
    activity, activity_offset = _read_activity(job, activity_offset)
    if activity:
        detail_parts.append(activity if activity.endswith("\n") else activity + "\n")
    boot, boot_read = _read_boot_log() if include_boot else ("", False)
    payload = {"next_seq": after_seq, "cursor": cursor, "feed": feed,
               "detail": "".join(detail_parts),
               "activity_offset": activity_offset,
               "state": record.get("state"), "boot": boot, "boot_read": boot_read}
    archive_status = job / 'archive-status.json'
    if archive_status.is_file() and not archive_status.is_symlink():
        payload['archive_status'] = json.loads(archive_status.read_text())
    if journal_error:
        payload["journal_error"] = journal_error
    if emit:
        print(json.dumps(payload, sort_keys=True))
    return payload


def _usage_summary(run_id, events, *, available=True):
    """Keep cost accounting independently of verbose prompts and tool logs."""
    from .budget import Budget
    entries = [event for event in events if event.get("kind") in
               {"reservation", "usage", "abandoned_request"}]
    budget = Budget.restore({}, entries)
    usage = [event["payload"] for event in entries if event["kind"] == "usage"]
    settled = {row["reservation"] for row in usage}
    unsettled = [event["payload"] for event in entries
                 if event["kind"] == "reservation" and event["payload"]["id"] not in settled]
    return {"schema_version": 1, "run_id": run_id, "available": available, "currency": "USD",
        "source": "recorded harness pricing estimates; provider invoice is authoritative",
        "estimated_settled_cost_usd": sum(row["cost"] for row in usage),
        "unsettled_reserved_cost_usd": sum(row["cost"] for row in unsettled),
        "estimated_total_including_unsettled_usd": budget.used_cost,
        "tokens_including_unsettled": budget.used_tokens,
        "requests_reserved": budget.turns, "responses_recorded": len(usage),
        "unsettled_requests": len(unsettled), "ledger": entries}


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
    run_events = []
    run_summary = None
    if store_path.is_file():
        store = Store(ROOT / "runs")
        try:
            store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            if record.get("run_id"):
                run_events = store.events(record["run_id"])
                worker_events = store.events(record["run_id"], "project_worker")
                project_results = store.events(record["run_id"], "project_result")
                run_summary = store.run(record["run_id"])
        finally:
            store.close()
        shutil.copyfile(store_path, artifacts / "state.sqlite3")
    report_state = (run_summary.get("state") if isinstance(run_summary, dict)
                    and run_summary.get("state") else record.get("state"))
    from .report import (normalize_search_measurement, project_performance_evidence,
                         project_speedup_summary)
    collected_events = []
    for event in run_events:
        if event.get("kind") == "optimizer_search_round":
            measured = normalize_search_measurement(event.get("payload") or {})
            if measured is not None:
                event = {**event, "payload": {**(event.get("payload") or {}), "measurement": measured}}
        collected_events.append(event)
    run_events = collected_events
    performance_policy = {"final_minimum_runtime_improvement": 0.05,
                          "maximum_case_slowdown": 0.05, "confidence_interval_gates": True}
    if (run_summary or {}).get("metadata", {}).get("workflow") != "cumulative-v1":
        performance_policy["search_minimum_runtime_improvement"] = 0.01
    usage_summary = _usage_summary(record.get("run_id"), run_events, available=run_summary is not None)
    dump(artifacts / "usage-summary.json", usage_summary)
    dump(artifacts / "report.json", {"project": project.metadata(), "run": run_summary,
        "api_usage": usage_summary,
        "state": report_state, "worker_events": worker_events,
        "project_results": project_results,
        "speedup_summary": project_speedup_summary(run_events),
        "performance_evidence": project_performance_evidence(run_events),
        "performance_policy": performance_policy})
    project_evidence = project_root / "runs/bundle"
    if project_evidence.is_dir():
        shutil.copytree(project_evidence, artifacts / "project-evidence", ignore=_compiler_cache_entries)
    for name in ("project.json", "source-lock.json", project.guide, "guide-approval.json"):
        source = project_root / name
        if source.is_file():
            shutil.copyfile(source, artifacts / name)
    if (job / "recovery.json").is_file():
        shutil.copyfile(job / "recovery.json", artifacts / "recovery.json")
    run_id = record.get("run_id")
    run_dir = ROOT / "runs" / run_id if run_id else None
    if run_dir and run_dir.is_dir():
        shutil.copytree(run_dir, artifacts / "run")
    tasks_root = (ROOT / "runs/projects" / project.id / ".tasks").resolve()
    task_values = _worker_task_paths([*worker_events, *[event for event in run_events
        if event.get("kind") == "project_task_created"]], project_results)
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
    archive = job / "artifacts.tar.gz"
    staging_archive = job / "artifacts.tar.gz.tmp"
    with tarfile.open(staging_archive, "w:gz") as output:
        for name in sorted(hashes):
            output.add(artifacts / name, arcname=name, recursive=False)
    result["archive_sha256"] = hashlib.sha256(staging_archive.read_bytes()).hexdigest()
    os.replace(staging_archive, archive)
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


def _compiler_cache_entries(directory, names):
    return [name for name in names if (Path(directory) / name).is_dir() and
            (Path(directory) / name / '.rustc_info.json').is_file()]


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


def _note_activity(path, message):
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _append_activity_log(str(path), redact_bytes((stamp + " # " + message + "\n").encode()))


def _load_controller(job):
    path = job / "controller.json"
    if path.is_symlink() or not path.is_file():
        raise ValueError("controller record is missing")
    record = json.loads(path.read_text())
    droplet_id, key_id = record.get("droplet_id"), record.get("ssh_key_id")
    if not isinstance(droplet_id, int) or not isinstance(key_id, int):
        raise ValueError("controller record is missing droplet identity")
    return record


def _read_controller_secret(name):
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if not directory:
        raise ValueError("systemd did not provide controller credentials")
    path = Path(directory) / name
    if path.is_symlink() or not path.is_file():
        raise ValueError("systemd controller credential is missing")
    value = path.read_text().strip()
    if not value or any(char.isspace() for char in value):
        raise ValueError("systemd controller credential is invalid")
    return value


def _worker_env():
    """Allowlist passed to the worker launcher. The droplet token stays here."""
    return {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": "/home/portlab", "LANG": "C.UTF-8"}


def _approve_for_worker(job, prepared):
    from .projects import approve_project_guide, load_project

    project = load_project(prepared["project_id"], ROOT)
    approval = {
        "reviewer": "portlab",
        "guide_hash": project.guide_hash,
        "source_hash": project.source_hash,
        "project_id": project.id,
        "configuration_hash": project.configuration_hash,
        "environment_lock_hash": (project.environment_lock or {}).get("sha256"),
        "workload_hash": project.workload_hash,
        "worker_config_hash": prepared.get("worker_config_hash"),
    }
    dump(job / "guide-approval.json", approval)
    approve_project_guide(project.id, "portlab", ROOT)
    return approval


def _start_worker(job_id, run_id):
    key = _read_controller_secret("deepseek")
    if not key.startswith("sk-"):
        raise ValueError("systemd provided an invalid DeepSeek credential")
    subprocess.run(
        ["/usr/bin/sudo", "-n", "/usr/local/sbin/portlab-start", job_id, run_id, "live"],
        input=(key + "\n").encode(), env=_worker_env(), check=True, timeout=180,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _wait_for_worker(job_id, sleep):
    while True:
        current = status(job_id, emit=False, worker_expected=True)
        state = current.get("state")
        if state in _COMPLETED_WORKFLOW_STATES or state == "failed":
            return state or "failed"
        sleep(_CONTROLLER_POLL_SECONDS)


def _package_artifacts(job_id, activity):
    try:
        manifest = _collect(job_id)
    except Exception as error:
        _note_activity(activity, "package failed: " + type(error).__name__)
        return False
    workflow = manifest.get("state") if isinstance(manifest, dict) else "unknown"
    (_job(job_id) / "package-ready").touch(mode=0o600)
    _note_activity(activity, "controller package-ready state=" + str(workflow))
    return True


def _wait_for_pickup(job, sleep, grace):
    ack = job / "pickup-acknowledged"
    remaining = grace
    while remaining > 0:
        if ack.is_file() and not ack.is_symlink():
            return True
        step = 5 if remaining > 5 else remaining
        sleep(step)
        remaining -= step
    return ack.is_file() and not ack.is_symlink()


def _delete_once(token, path):
    request = Request(_DO_API + path, method="DELETE",
                      headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    try:
        with urlopen(request, timeout=30) as response:
            response.read()
    except HTTPError as error:
        if error.code == 404:
            return
        raise RuntimeError(f"DigitalOcean API DELETE failed with HTTP {error.code}") from None
    except (URLError, TimeoutError, OSError) as error:
        raise RuntimeError("DigitalOcean API DELETE failed: " + type(error).__name__) from None


def _delete_with_retries(token, path, sleep, attempts=3):
    last = None
    for attempt in range(attempts):
        try:
            _delete_once(token, path)
            return
        except RuntimeError as error:
            last = error
            if attempt + 1 < attempts:
                sleep(1)
    raise last


def _delete_controller_droplet(controller, sleep, activity):
    token = _read_controller_secret("digitalocean")
    key_deleted = True
    try:
        _delete_with_retries(token, "/account/keys/" + str(int(controller["ssh_key_id"])), sleep)
    except Exception:
        key_deleted = False
        _note_activity(activity, "controller SSH key delete failed")
    _delete_with_retries(token, "/droplets/" + str(int(controller["droplet_id"])), sleep)
    return key_deleted


def _upload_with_deadline(job, job_id, state):
    outcome = []
    canceled = threading.Event()
    status_lock = threading.Lock()
    attempt = uuid.uuid4().hex

    def publish(status, error_type=None):
        from .logstore import write_archive_status
        value = {'status': status, 'attempt_id': attempt, 'workflow_status': state,
                 'error_type': error_type}
        with status_lock:
            if canceled.is_set() and status != 'timed_out':
                return
            dump(job / 'archive-status.json', value)
        try:
            write_archive_status(job_id, state, status, attempt, error_type=error_type)
        except Exception as error:
            _note_activity(job / 'activity.log', 'archive status persistence failed: ' + type(error).__name__)

    def upload():
        publish('uploading')
        try:
            uploaded = upload_finished_run(job, job_id, state=state, root=ROOT, cancel_event=canceled)
            if canceled.is_set():
                return
            manifest_path = job / 'archive-manifest.json'
            missing = json.loads(manifest_path.read_text()).get('missing_evidence', []) if manifest_path.is_file() else ['archive-manifest']
            archive_state = 'incomplete' if uploaded and missing else 'complete' if uploaded else 'skipped'
            publish(archive_state)
            outcome.append(('log upload incomplete' if archive_state == 'incomplete' else
                            "log upload complete" if uploaded else "log upload skipped", archive_state != 'incomplete'))
        except Exception as error:
            if canceled.is_set():
                return
            publish('failed', type(error).__name__)
            outcome.append(("log upload failed: " + type(error).__name__, False))

    worker = threading.Thread(target=upload, daemon=True)
    worker.start()
    worker.join(_LOG_UPLOAD_TIMEOUT_SECONDS)
    if outcome:
        return outcome[0]
    canceled.set()
    # The metadata write has its own small bound; cleanup cannot wait on a
    # stalled artifact connection or let a late worker overwrite the timeout.
    marker = threading.Thread(target=publish, args=('timed_out',), daemon=True)
    marker.start()
    marker.join(5)
    return "log upload timed out", False


def _cleanup_worker_credential(job_id):
    """Remove the worker-readable API credential after the full job lifetime."""
    path = Path("/run/portlab-private") / (job_id + "-worker-credentials")
    if path.is_symlink():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        try:
            shutil.rmtree(path)
        except PermissionError:
            # The parent is root-owned; the root controller removes this after
            # the unprivileged supervisor process exits.
            pass


def _run_controller_job(job, job_id, activity, sleep, grace):
    with _vm_activity(activity_path=activity):
        prepared = _prepare_job(job_id)
    state = prepared.get("state") or "failed"
    run_id = prepared.get("run_id")
    if state != "blocked" and isinstance(run_id, str) and re.fullmatch(r"[a-f0-9]{12}", run_id):
        _approve_for_worker(job, prepared)
        while True:
            try:
                _start_worker(job_id, run_id)
            except (OSError, subprocess.SubprocessError, ValueError) as error:
                detail = error.stderr.decode(errors="replace") if isinstance(error, subprocess.CalledProcessError) and error.stderr else str(error)
                _note_activity(activity, "worker start failed: " + type(error).__name__ + " " + detail[-1200:])
                state = "failed"
                break
            state = _wait_for_worker(job_id, sleep)
            if state != "paused" or not _recover_timeout(job, run_id):
                break
            _note_activity(activity, "resuming same run after unanswered API timeout")
            sleep(5)
    from .recovery import SNAPSHOT_STATES
    if state in SNAPSHOT_STATES and isinstance(run_id, str):
        try:
            from .recovery import capture
            capture(job, root=ROOT)
        except Exception as error:
            _note_activity(activity, "recovery archive failed: " + type(error).__name__)
            code = ('snapshot-size-limit' if isinstance(error, ValueError) and 'size limit' in str(error)
                    else 'pending-tool-mutation' if isinstance(error, ValueError) and 'pending tool' in str(error)
                    else 'snapshot-failed')
            dump(job / "recovery-status.json", {"status": "failed", "error_type": type(error).__name__,
                                                "code": code})
        else:
            dump(job / "recovery-status.json", {"status": "complete", "snapshot_state": state,
                                                "automatic_resume": state == "paused"})
    try:
        _package_artifacts(job_id, activity)
    except Exception as error:
        _note_activity(activity, "package failed: " + type(error).__name__)
    _note_activity(activity, "controller finished state=" + str(state))
    _wait_for_pickup(job, sleep, grace)
    return state


def _recover_timeout(job, run_id):
    """Restart only an unanswered request, with a durable run-wide allowance."""
    from .config import load_config
    from .store import Store
    config_path = job / "worker-config.toml"
    config = load_config(config_path if config_path.is_file() else None)
    store = Store(ROOT / "runs")
    try:
        results = store.events(run_id, "project_result")
        if not results or results[-1]["payload"].get("reason") != "client timeout before a response body":
            return False
        recoveries = store.events(run_id, "controller_timeout_recovery")
        if len(recoveries) >= config["api"]["timeout_restarts"]:
            return False
        if store.db.execute("SELECT 1 FROM calls WHERE run_id=? AND state='pending'", (run_id,)).fetchone():
            return False
        store.event(run_id, "controller_timeout_recovery", {
            "attempt": len(recoveries) + 1, "paused_result_seq": results[-1]["seq"],
            "limit": config["api"]["timeout_restarts"]})
        return True
    finally:
        store.close()


def supervise(job_id, *, sleep=time.sleep, grace=_PICKUP_GRACE_SECONDS):
    """Prepare, run, package, upload logs, and delete this droplet."""
    job = _job(job_id)
    activity = job / "activity.log"
    controller = _load_controller(job)
    _note_activity(activity, "controller started")
    key_deleted = False
    droplet_deleted = False
    uploaded = False
    try:
        state = "failed"
        try:
            state = _run_controller_job(job, job_id, activity, sleep, grace) or "failed"
        except Exception:
            _note_activity(activity, "controller failed")
            _append_activity_log(str(activity), redact_bytes(traceback.format_exc().encode()))
            state = "failed"
            _wait_for_pickup(job, sleep, grace)
        message, uploaded = _upload_with_deadline(job, job_id, state)
        _note_activity(activity, message)
    finally:
        try:
            _cleanup_worker_credential(job_id)
        except OSError:
            _note_activity(activity, "controller credential cleanup failed")
        try:
            key_deleted = _delete_controller_droplet(controller, sleep, activity)
        except Exception:
            _note_activity(activity, "controller delete failed")
        else:
            droplet_deleted = True
            _note_activity(activity, "controller deleted droplet")
    return int(not (uploaded and droplet_deleted and key_deleted))


def main(argv=None):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("prepare", "collect"):
        item = sub.add_parser(command); item.add_argument("job_id")
    status_parser = sub.add_parser("status"); status_parser.add_argument("job_id")
    logs_parser = sub.add_parser("logs")
    logs_parser.add_argument("job_id")
    logs_parser.add_argument("--after-seq", type=int, default=0)
    logs_parser.add_argument("--after-cursor", default="")
    logs_parser.add_argument("--activity-offset", type=int, default=0)
    logs_parser.add_argument("--boot", action="store_true")
    execute_parser = sub.add_parser("execute")
    execute_parser.add_argument("job_id"); execute_parser.add_argument("run_id")
    execute_parser.add_argument("mode", choices=["live", "offline"])
    supervise_parser = sub.add_parser("supervise")
    supervise_parser.add_argument("job_id")
    args = parser.parse_args(argv)
    if args.command == "prepare":
        prepare(args.job_id)
    elif args.command == "execute":
        raise SystemExit(execute(args.job_id, args.run_id, args.mode))
    elif args.command == "status":
        status(args.job_id)
    elif args.command == "logs":
        logs(args.job_id, after_seq=args.after_seq, after_cursor=args.after_cursor,
             activity_offset=args.activity_offset, include_boot=args.boot)
    elif args.command == "supervise":
        raise SystemExit(supervise(args.job_id))
    else:
        _collect(args.job_id)


if __name__ == "__main__":
    main()
