import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness import cli, config, portlab_remote, project_workflow, projects, store


JOB_ID = "abcdef012345"
RUN_ID = "123456abcdef"


def test_collection_delivers_verified_final_wheel_instead_of_intermediate(tmp_path):
    tasks = tmp_path / ".tasks"
    task = tasks / "worker"
    intermediate = task / "runs/sandbox/worker/wheelhouse/demo-1-py3-none-any.whl"
    final = task / "runs/sandbox/worker/final-wheelhouse/demo-1-cp312-cp312-linux_x86_64.whl"
    for wheel, contents in ((intermediate, b"extension scaffold"), (final, b"assembled distribution")):
        wheel.parent.mkdir(parents=True)
        wheel.write_bytes(contents)
    events = [{"payload": {"accepted_commit": "a" * 40, "task": str(task),
        "verification": {"wheel": {"final_wheel": str(final),
            "final_wheel_sha256": hashlib.sha256(final.read_bytes()).hexdigest()}}}}]

    portlab_remote._copy_accepted_wheel(events, tasks, tmp_path / "artifacts")

    assert (tmp_path / "artifacts/wheels" / final.name).read_bytes() == b"assembled distribution"
    assert not (tmp_path / "artifacts/wheels" / intermediate.name).exists()
    final.write_bytes(b"later build with same filename")
    with pytest.raises(ValueError, match="differs from its verified artifact"):
        portlab_remote._copy_accepted_wheel(events, tasks, tmp_path / "other-artifacts")


@pytest.mark.parametrize("missing", [True, False])
def test_collection_rejects_missing_or_escaped_accepted_wheel(tmp_path, missing):
    tasks = tmp_path / ".tasks"
    task = tasks / "worker"
    task.mkdir(parents=True)
    wheel = task / "missing.whl" if missing else tmp_path / "outside.whl"
    if not missing:
        wheel.write_bytes(b"outside")
    events = [{"payload": {"accepted_commit": "a" * 40, "task": str(task),
        "verification": {"wheel": {"final_wheel": str(wheel), "final_wheel_sha256": "0" * 64}}}}]

    with pytest.raises(ValueError, match="missing or outside"):
        portlab_remote._copy_accepted_wheel(events, tasks, tmp_path / "artifacts")


def test_execute_does_not_treat_its_own_systemd_unit_as_active(monkeypatch, tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    (job / "remote-job.json").write_text(json.dumps({
        "run_id": RUN_ID, "project_id": "segno-test", "state": "awaiting_guide"}))
    monkeypatch.setattr(portlab_remote, "_job", lambda _job_id: job)
    monkeypatch.setattr(portlab_remote, "ROOT", tmp_path)
    monkeypatch.setattr(portlab_remote, "status",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(
                            AssertionError("execute must not inspect its own active unit")))
    monkeypatch.setattr(cli, "main", lambda argv, **_kwargs: 0)

    class FakeStore:
        def __init__(self, _path):
            pass

        def run(self, run_id):
            assert run_id == RUN_ID
            return {"state": "created"}

        def close(self):
            pass

    monkeypatch.setattr(store, "Store", FakeStore)

    assert portlab_remote.execute(JOB_ID, RUN_ID, "profile") == 0
    updated = json.loads((job / "remote-job.json").read_text())
    assert updated["state"] == "created"
    assert updated["exit_code"] == 0


def test_execute_preserves_blocked_workflow_state_when_cli_returns_nonzero(monkeypatch, tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    (job / "remote-job.json").write_text(json.dumps({
        "run_id": RUN_ID, "project_id": "sample-project", "state": "running"}))
    monkeypatch.setattr(portlab_remote, "_job", lambda _job_id: job)
    monkeypatch.setattr(portlab_remote, "ROOT", tmp_path)
    monkeypatch.setattr(cli, "main", lambda _argv, **_kwargs: 1)

    class FakeStore:
        total_calls = 0

        def __init__(self, _path):
            pass

        def run(self, _run_id):
            FakeStore.total_calls += 1
            return {"state": "created" if FakeStore.total_calls == 1 else "blocked"}

        def close(self):
            pass

    monkeypatch.setattr(store, "Store", FakeStore)

    assert portlab_remote.execute(JOB_ID, RUN_ID, "profile") == 1
    updated = json.loads((job / "remote-job.json").read_text())
    assert updated["state"] == "blocked"
    assert updated["exit_code"] == 1


def test_status_reports_preparing_before_the_remote_record_exists(monkeypatch, tmp_path, capsys):
    job = tmp_path / "job"
    job.mkdir()
    monkeypatch.setattr(portlab_remote, "_job", lambda _job_id: job)

    result = portlab_remote.status(JOB_ID)

    assert result == {"ready": False, "state": "preparing"}
    assert json.loads(capsys.readouterr().out) == result


@pytest.mark.parametrize("unit_state", ["inactive", "unknown", "failed", "active"])
@pytest.mark.parametrize(("persisted_state", "exit_code"), [
    ("failed", 2), ("failed", None), ("writer", 2)])
def test_status_preserves_finished_failure_after_systemd_collects_unit(
        monkeypatch, tmp_path, unit_state, persisted_state, exit_code):
    job = tmp_path / "job"
    job.mkdir()
    record = {"run_id": RUN_ID, "state": persisted_state, "finished_at": 100.0}
    if exit_code is not None:
        record["exit_code"] = exit_code
    (job / "remote-job.json").write_text(json.dumps(record))
    monkeypatch.setattr(portlab_remote, "_job", lambda _job_id: job)
    monkeypatch.setattr(portlab_remote, "ROOT", tmp_path)
    monkeypatch.setattr(portlab_remote.subprocess, "run", lambda *_args, **_kwargs:
                        SimpleNamespace(stdout=unit_state))
    database = store.Store(tmp_path / "runs")
    database.create(RUN_ID, {})
    database.state(RUN_ID, "writer")
    database.close()

    result = portlab_remote.status(JOB_ID, emit=False)

    assert result["state"] == ("running" if unit_state == "active" else "failed")
    assert result["progress"]["phase"] == ("writer" if unit_state == "active" else "failed")
    if unit_state != "active":
        assert result["progress"]["last_workflow_phase"] == "writer"
        assert result["progress"]["terminal"] is True
    assert result.get("exit_code") == exit_code


@pytest.mark.parametrize("state", ["accepted", "completed", "no_worthwhile_hotspot",
                                   "ranked_search_exhausted", "blocked"])
def test_status_preserves_completed_workflow_outcome(monkeypatch, tmp_path, state):
    job = tmp_path / "job"
    job.mkdir()
    (job / "remote-job.json").write_text(json.dumps({
        "run_id": RUN_ID, "state": state, "finished_at": 100.0, "exit_code": 1}))
    monkeypatch.setattr(portlab_remote, "_job", lambda _job_id: job)
    monkeypatch.setattr(portlab_remote, "ROOT", tmp_path)
    monkeypatch.setattr(portlab_remote.subprocess, "run", lambda *_args, **_kwargs:
                        SimpleNamespace(stdout="failed"))
    database = store.Store(tmp_path / "runs")
    database.create(RUN_ID, {})
    database.state(RUN_ID, state)
    database.close()

    assert portlab_remote.status(JOB_ID, emit=False)["state"] == state


@pytest.mark.parametrize("unit_state", ["inactive", "unknown", "failed"])
def test_supervisor_persists_failure_when_launched_worker_disappears(monkeypatch, tmp_path, unit_state):
    job = tmp_path / "job"
    job.mkdir()
    record_path = job / "remote-job.json"
    record_path.write_text(json.dumps({"run_id": RUN_ID, "state": "awaiting_guide"}))
    monkeypatch.setattr(portlab_remote, "_job", lambda _job_id: job)
    monkeypatch.setattr(portlab_remote, "ROOT", tmp_path)
    monkeypatch.setattr(portlab_remote.subprocess, "run", lambda *_args, **_kwargs:
                        SimpleNamespace(stdout=unit_state))
    database = store.Store(tmp_path / "runs")
    database.create(RUN_ID, {})
    database.event(RUN_ID, "project_phase", {"phase": "writer"})
    database.state(RUN_ID, "writer")
    database.close()

    result = portlab_remote.status(JOB_ID, emit=False, worker_expected=True)

    assert result["state"] == "failed"
    assert result["last_phase"] == "writer"
    assert "without a terminal workflow receipt" in result["failure_reason"]
    assert json.loads(record_path.read_text())["state"] == "failed"
    database = store.Store(tmp_path / "runs")
    assert database.run(RUN_ID)["state"] == "failed"
    assert len(database.events(RUN_ID, "run_failed")) == 1
    database.close()


def test_dump_publishes_a_complete_remote_record(tmp_path):
    from harness.runtime import dump

    path = tmp_path / "remote-job.json"
    dump(path, {"state": "preparing"})
    dump(path, {"ready": True, "state": "awaiting_guide"})

    assert json.loads(path.read_text()) == {"ready": True, "state": "awaiting_guide"}
    assert list(tmp_path.glob(".*.tmp")) == []


def test_status_exposes_current_phase_and_recent_run_activity(monkeypatch, tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    (job / "remote-job.json").write_text(json.dumps({
        "run_id": RUN_ID, "project_id": "sample-project", "state": "research"}))
    monkeypatch.setattr(portlab_remote, "_job", lambda _job_id: job)
    monkeypatch.setattr(portlab_remote, "ROOT", tmp_path)
    monkeypatch.setattr(portlab_remote.time, "time", lambda: 200.0)
    monkeypatch.setattr(portlab_remote.subprocess, "run", lambda *args, **kwargs:
                        SimpleNamespace(stdout="active"))

    class FakeStore:
        def __init__(self, _path):
            pass

        def run(self, run_id):
            assert run_id == RUN_ID
            return {"state": "research", "metadata": {"phase": "research"}}

        def events(self, run_id, kind=None):
            assert run_id == RUN_ID
            return [
                {"kind": "project_phase", "payload": {"phase": "research"}, "at": 170.0},
                {"kind": "message", "payload": {"session": "researcher"}, "at": 195.0},
            ]

        def close(self):
            pass

    monkeypatch.setattr(store, "Store", FakeStore)

    result = portlab_remote.status(JOB_ID, emit=False)

    assert result["state"] == "running"
    assert result["progress"] == {"phase": "research", "last_event_kind": "message",
        "last_event_at": 195.0, "last_event_age_seconds": 5.0, "last_session": "researcher"}


def test_collect_evidence_preserves_logs_and_omits_sandbox_scratch(tmp_path):
    source = tmp_path / "source"
    (source / "sandbox/rustup/toolchains").mkdir(parents=True)
    (source / "sandbox/rustup/toolchains/cache").write_text("reusable toolchain")
    (source / "check.log").write_text("compiler output")
    destination = tmp_path / "destination"

    portlab_remote._copy_worker_evidence(source, destination)

    assert (destination / "check.log").read_text() == "compiler output"
    assert not (destination / "sandbox").exists()


def test_failed_project_result_task_and_declared_outputs_are_collectable(tmp_path):
    task = tmp_path / "project" / ".tasks" / "task-1"
    (task / "runs/controller").mkdir(parents=True)
    (task / "candidate/src/sample").mkdir(parents=True)
    (task / "candidate/src/sample/core.py").write_text("candidate output")
    (task / "candidate/private.txt").write_text("not declared")
    (task / "runs/controller/project-task.json").write_text(json.dumps({
        "declared_outputs": ["candidate/src/sample/core.py"]}))
    failures = [{"kind": "project_result", "payload": {"task": str(task)}}]

    task_paths = portlab_remote._worker_task_paths([], failures)
    assert task_paths == [str(task)]
    destination = tmp_path / "collected/worker-0"
    destination.mkdir(parents=True)
    portlab_remote._copy_declared_task_outputs(task, destination)

    assert (destination / "candidate/src/sample/core.py").read_text() == "candidate output"
    assert not (destination / "candidate/private.txt").exists()


def test_declared_task_output_cannot_escape_candidate_scope(tmp_path):
    task = tmp_path / "task"
    (task / "runs/controller").mkdir(parents=True)
    (task / "runs/controller/project-task.json").write_text(json.dumps({
        "declared_outputs": ["candidate/../../secret"]}))

    with pytest.raises(ValueError, match="escaped candidate scope"):
        portlab_remote._copy_declared_task_outputs(task, tmp_path / "collected")


def test_logs_returns_new_events_and_redacted_journal_lines(monkeypatch, tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    (job / "remote-job.json").write_text(json.dumps({"run_id": RUN_ID, "state": "research"}))
    monkeypatch.setattr(portlab_remote, "_job", lambda _job_id: job)
    monkeypatch.setattr(portlab_remote, "ROOT", tmp_path)

    class FakeStore:
        def __init__(self, _path):
            pass

        def events(self, run_id):
            assert run_id == RUN_ID
            return [
                {"seq": 1, "kind": "created", "payload": {}, "at": 10},
                {"seq": 2, "kind": "tool_result", "payload": {
                    "name": "run_cmd",
                    "receipt": {"is_error": False, "value": {"command_id": "wheel", "status": "done"}},
                }, "at": 20},
            ]

        def close(self):
            pass

    monkeypatch.setattr(store, "Store", FakeStore)
    cursor = "s=abc;i=2;b=def;m=1;t=2;x=1"

    def run(argv, **kwargs):
        assert argv[0] == "/usr/bin/journalctl"
        assert argv[1:3] == ["--after-cursor", "s=abc;i=1;b=def;m=1;t=1;x=1"]
        assert "-u" in argv and "portlab-job-" + JOB_ID in argv
        message = json.dumps({"MESSAGE": "worker sk-supersecretvalue\nnext",
                              "__CURSOR": cursor, "__REALTIME_TIMESTAMP": "1700000000000000"})
        return SimpleNamespace(returncode=0, stdout=message + "\n", stderr="")

    monkeypatch.setattr(portlab_remote.subprocess, "run", run)
    boot = tmp_path / "cloud-init-output.log"
    boot.write_text("boot ok\n")
    activity = b"$ pytest\ncompile sk-supersecretvalue\n"
    (job / "activity.log").write_bytes(activity)

    result = portlab_remote.logs(JOB_ID, after_seq=1,
                                 after_cursor="s=abc;i=1;b=def;m=1;t=1;x=1", emit=False)
    feed = "".join(result["feed"])
    detail = result["detail"]
    assert result["next_seq"] == 2
    assert result["cursor"] == cursor
    assert result["activity_offset"] == len(activity)
    assert "created" not in feed
    assert "action run_cmd" in feed
    assert "event" in detail and "journal" in detail
    assert "compile" in detail
    assert "sk-supersecretvalue" not in feed and "sk-supersecretvalue" not in detail
    assert "[REDACTED]" in detail
    text, found = portlab_remote._read_boot_log(boot)
    assert found and "boot ok" in text


def test_logs_rejects_an_invalid_journal_cursor():
    with pytest.raises(ValueError, match="journal cursor"):
        portlab_remote._journal_lines(JOB_ID, "cursor with spaces")


def test_prepare_profiles_with_default_worker_config(monkeypatch, tmp_path):
    job_id = JOB_ID
    job = tmp_path / "job"
    job.mkdir()
    (job / "request.json").write_text(json.dumps({
        "target": "sample", "test_profile": "optional-dependencies:test"}))
    spec = SimpleNamespace(id="sample-project", environment_lock={"locked": True},
        workload="workloads/user.json",
        source_hash="source-hash", guide_hash="guide-hash", metadata=lambda: {"id": "sample-project"})
    sentinel_config = {"limits": {}}
    observed = {}
    monkeypatch.setattr(portlab_remote, "_job", lambda _job_id: job)
    monkeypatch.setattr(portlab_remote, "ROOT", tmp_path)
    prepare_calls = {}
    monkeypatch.setattr(projects, "prepare_project", lambda *args, **kwargs:
                        prepare_calls.update(kwargs) or spec)
    monkeypatch.setattr(config, "load_config", lambda *args, **kwargs: sentinel_config)
    monkeypatch.setattr(project_workflow, "profile_project",
                        lambda actual_spec, actual_config: observed.update(
                            spec=actual_spec, config=actual_config) or {"passed": False})
    monkeypatch.setattr(portlab_remote, "_stage_guide", lambda *_args: None)

    result = portlab_remote.prepare(job_id)

    assert result["project_id"] == "sample-project"
    assert prepare_calls["test_profile"] == "optional-dependencies:test"
    assert observed == {"spec": spec, "config": sentinel_config}


def test_prepare_freezes_a_derived_workload_before_profiling(monkeypatch, tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    (job / "request.json").write_text(json.dumps({"target": "sample"}))
    spec = SimpleNamespace(id="sample-project", environment_lock={"locked": True}, workload=None,
        source_hash="source-hash", guide_hash="guide-hash", metadata=lambda: {"id": "sample-project"})
    frozen = SimpleNamespace(id="sample-project", environment_lock={"locked": True},
        workload="runs/controller/workloads/abc.json", source_hash="source-hash",
        guide_hash="guide-hash", metadata=lambda: {"id": "sample-project", "workload_hash": "abc"})
    observed = {}
    monkeypatch.setattr(portlab_remote, "_job", lambda _job_id: job)
    monkeypatch.setattr(portlab_remote, "ROOT", tmp_path)
    monkeypatch.setattr(projects, "prepare_project", lambda *_args, **_kwargs: spec)
    monkeypatch.setattr(projects, "freeze_derived_workload", lambda actual: observed.update(frozen_from=actual) or frozen)
    monkeypatch.setattr(config, "load_config", lambda *_args, **_kwargs: {"limits": {}})
    monkeypatch.setattr(project_workflow, "profile_project",
                        lambda actual_spec, _config: observed.update(profiled=actual_spec) or {"passed": False})
    monkeypatch.setattr(portlab_remote, "_stage_guide", lambda *_args: None)

    portlab_remote.prepare(JOB_ID)

    assert observed["frozen_from"] is spec
    assert observed["profiled"] is frozen


def test_prepare_uses_explicit_target_when_library_has_no_derived_workload(monkeypatch, tmp_path):
    from harness import cumulative
    job = tmp_path / "job"
    job.mkdir()
    target_path = job / "target-workload.json"
    fixture = Path(__file__).parent / "fixtures/construct/target-workload.json"
    target_path.write_bytes(fixture.read_bytes())
    _, target_digest = cumulative.read_targets(target_path)
    (job / "request.json").write_text(json.dumps({
        "target": "construct", "version": "2.10.70", "workflow": "cumulative-v1",
        "target_workload_file": str(target_path), "target_workload_hash": target_digest}))
    spec = SimpleNamespace(id="construct-project", environment_lock={"locked": True}, workload=None,
        source_hash="source-hash", guide_hash="guide-hash", metadata=lambda: {"id": "construct-project"})
    frozen = SimpleNamespace(id="construct-project", environment_lock={"locked": True},
        workload="runs/controller/workloads/target.json", source_hash="source-hash",
        guide_hash="guide-hash", metadata=lambda: {"id": "construct-project", "workload": "target.json"})
    observed = {}
    monkeypatch.setattr(portlab_remote, "_job", lambda _job_id: job)
    monkeypatch.setattr(portlab_remote, "ROOT", tmp_path)
    monkeypatch.setattr(projects, "prepare_project", lambda *_args, **_kwargs: spec)
    monkeypatch.setattr(projects, "configure_project", lambda project_id, **kwargs:
                        observed.update(configured=(project_id, kwargs)) or frozen)
    monkeypatch.setattr(projects, "freeze_derived_workload",
                        lambda _spec: (_ for _ in ()).throw(AssertionError("must use the target workload")))
    monkeypatch.setattr(config, "load_config", lambda *_args, **_kwargs: {"limits": {}})
    monkeypatch.setattr(project_workflow, "profile_project",
                        lambda actual_spec, _config: observed.update(profiled=actual_spec) or {"passed": False})
    monkeypatch.setattr(portlab_remote, "_stage_guide", lambda *_args: None)

    result = portlab_remote.prepare(JOB_ID)

    assert observed["configured"][0] == spec.id
    assert observed["configured"][1]["workload"] == target_path
    assert observed["profiled"] is frozen
    assert result["target_workload_hash"] == target_digest


@pytest.mark.parametrize("baseline_failure", [False, True])
def test_prepare_records_workload_or_reference_baseline_blocker(monkeypatch, tmp_path, baseline_failure):
    from harness.project_workloads import WorkloadSourceError
    from harness.project_build import BuildBlocker
    job = tmp_path / "job"
    job.mkdir()
    (job / "request.json").write_text(json.dumps({"target": "sample"}))
    spec = SimpleNamespace(id="sample-project", environment_lock={"locked": True}, workload=None,
        source_hash="source-hash", guide_hash="guide-hash", metadata=lambda: {"id": "sample-project"})
    monkeypatch.setattr(portlab_remote, "_job", lambda _job_id: job)
    monkeypatch.setattr(portlab_remote, "ROOT", tmp_path)
    monkeypatch.setattr(projects, "prepare_project", lambda *_args, **_kwargs: spec)
    blocker = (BuildBlocker("baseline", "baseline-failed", "reference suite failed", "inspect baseline")
               if baseline_failure else WorkloadSourceError())
    monkeypatch.setattr(projects, "freeze_derived_workload", lambda _spec: (_ for _ in ()).throw(blocker))
    monkeypatch.setattr(project_workflow, "profile_project", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("profiled")))
    monkeypatch.setattr(portlab_remote, "_stage_guide", lambda *_args: None)

    result = portlab_remote.prepare(JOB_ID)

    assert result["state"] == "blocked"
    assert result["run_id"] is None
    assert result["profile"]["blocker"]["code"] == ("baseline-failed" if baseline_failure else "workloads-missing")


def _controller_job(tmp_path, monkeypatch):
    monkeypatch.setattr(portlab_remote, 'ROOT', tmp_path)
    job = tmp_path / "job"
    job.mkdir()
    (job / "controller.json").write_text(json.dumps({"droplet_id": 23, "ssh_key_id": 17}))
    (job / 'remote-job.json').write_text(json.dumps({'run_id': RUN_ID, 'project_id': 'sample'}))
    (job / 'request.json').write_text(json.dumps({'target': 'sample'}))
    (job / 'artifacts').mkdir()
    (job / 'artifacts/report.json').write_text('{}')
    bundle = job / 'artifacts/worker-0/runs/bundle'
    bundle.mkdir(parents=True)
    for name in ('review-witness-receipts.json', 'final-samples.json', 'run-provenance.json'):
        (bundle / name).write_text('{}')
    (tmp_path / 'runs' / RUN_ID).mkdir(parents=True)
    (tmp_path / 'runs' / RUN_ID / 'transcript.jsonl').write_text('{}\n')
    secrets = tmp_path / "credentials"
    secrets.mkdir()
    (secrets / "deepseek").write_text("sk-worker-secret\n")
    (secrets / "digitalocean").write_text("dop_v1_controller_secret\n")
    return job, secrets


def test_supervise_starts_the_worker_without_the_droplet_token_then_deletes_it(monkeypatch, tmp_path):
    job, secrets = _controller_job(tmp_path, monkeypatch)
    project = SimpleNamespace(
        id="sample-project", guide_hash="g" * 64, source_hash="s" * 64,
        configuration_hash="c" * 64, environment_lock={"sha256": "e" * 64},
        workload_hash="w" * 64)
    prepared = {"state": "awaiting_guide", "run_id": RUN_ID, "project_id": project.id,
                "worker_config_hash": None}
    launches = []
    deletes = []
    states = iter(("running", "accepted"))
    monkeypatch.setenv("DIGITALOCEAN_TOKEN", "dop_v1_controller_secret")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(secrets))
    monkeypatch.setattr(portlab_remote, "_job", lambda _job_id: job)
    monkeypatch.setattr(portlab_remote, "_prepare_job", lambda _job_id: prepared)
    monkeypatch.setattr(projects, "load_project", lambda *_args, **_kwargs: project)
    monkeypatch.setattr(projects, "approve_project_guide", lambda *_args, **_kwargs: {"reviewer": "portlab"})
    monkeypatch.setattr(portlab_remote, "status", lambda *_args, **_kwargs: {"state": next(states)})
    monkeypatch.setattr(portlab_remote, "_collect", lambda _job_id: {"state": "accepted"})

    def run(argv, **kwargs):
        launches.append((argv, kwargs.get("env"), kwargs.get("input")))
        return SimpleNamespace(returncode=0)

    def opener(request, timeout=30):
        deletes.append((request.get_method(), request.full_url))
        assert "dop_v1_controller_secret" not in request.full_url

        class Response:
            def read(self):
                return b""

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        return Response()

    monkeypatch.setattr(portlab_remote.subprocess, "run", run)
    monkeypatch.setattr(portlab_remote, "urlopen", opener)

    def sleep(seconds):
        if len(deletes) == 0 and (job / "activity.log").exists() and b"package-ready" in (job / "activity.log").read_bytes():
            (job / "pickup-acknowledged").write_text("ok")

    assert portlab_remote.supervise(JOB_ID, sleep=sleep, grace=15) == 0

    argv, env, stdin = launches[0]
    assert argv == ["/usr/bin/sudo", "-n", "/usr/local/sbin/portlab-start", JOB_ID, RUN_ID, "live"]
    assert env == {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": "/home/portlab", "LANG": "C.UTF-8"}
    assert stdin == b"sk-worker-secret\n"
    assert "dop_v1_controller_secret" not in json.dumps(env)
    approval = json.loads((job / "guide-approval.json").read_text())
    assert approval["reviewer"] == "portlab"
    assert approval["project_id"] == project.id
    assert [url for _method, url in deletes] == [
        "https://api.digitalocean.com/v2/account/keys/17",
        "https://api.digitalocean.com/v2/droplets/23",
    ]
    activity = (job / "activity.log").read_text()
    assert "controller package-ready state=accepted" in activity
    assert "log upload skipped" in activity
    assert "controller deleted droplet" in activity
    assert "dop_v1_controller_secret" not in activity
    assert "sk-worker-secret" not in activity


def test_supervise_keeps_the_droplet_when_delete_fails(monkeypatch, tmp_path):
    from io import BytesIO
    from urllib.error import HTTPError
    job, secrets = _controller_job(tmp_path, monkeypatch)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(secrets))
    monkeypatch.setattr(portlab_remote, "_job", lambda _job_id: job)
    monkeypatch.setattr(portlab_remote, "_prepare_job",
                        lambda _job_id: {"state": "blocked", "run_id": None, "project_id": "sample"})
    monkeypatch.setattr(portlab_remote, "_collect", lambda _job_id: {"state": "blocked"})
    monkeypatch.setattr(portlab_remote.subprocess, "run",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("worker started")))

    def opener(request, timeout=30):
        raise HTTPError(request.full_url, 500, "no", hdrs=None, fp=BytesIO(b"dop_v1_controller_secret"))

    monkeypatch.setattr(portlab_remote, "urlopen", opener)
    assert portlab_remote.supervise(JOB_ID, sleep=lambda _seconds: None, grace=0) == 1
    activity = (job / "activity.log").read_text()
    assert "log upload skipped" in activity
    assert "controller delete failed" in activity
    assert "controller deleted droplet" not in activity
    assert "dop_v1_controller_secret" not in activity
    assert "sk-worker-secret" not in activity


class _Connection:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, *_args, **_kwargs):
        return None

    def executemany(self, *_args, **_kwargs):
        return None

    def commit(self):
        return None


def _record_deletes(deletes):
    def opener(request, timeout=30):
        deletes.append(request.full_url)

        class Response:
            def read(self):
                return b""

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        return Response()

    return opener


def test_supervise_uploads_before_delete_and_keeps_the_url_out_of_the_worker(monkeypatch, tmp_path):
    job, secrets = _controller_job(tmp_path, monkeypatch)
    url = "postgresql://portlab:secret@db.example/portlab"
    (secrets / "database").write_text(url + "\n")
    project = SimpleNamespace(
        id="sample-project", guide_hash="g" * 64, source_hash="s" * 64,
        configuration_hash="c" * 64, environment_lock={"sha256": "e" * 64},
        workload_hash="w" * 64)
    prepared = {"state": "awaiting_guide", "run_id": RUN_ID, "project_id": project.id,
                "worker_config_hash": None}
    order = []
    deletes = []
    states = iter(("running", "accepted"))
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(secrets))
    monkeypatch.setattr(portlab_remote, "_job", lambda _job_id: job)
    monkeypatch.setattr(portlab_remote, "_prepare_job", lambda _job_id: prepared)
    monkeypatch.setattr(projects, "load_project", lambda *_args, **_kwargs: project)
    monkeypatch.setattr(projects, "approve_project_guide", lambda *_args, **_kwargs: {"reviewer": "portlab"})
    monkeypatch.setattr(portlab_remote, "status", lambda *_args, **_kwargs: {"state": next(states)})
    monkeypatch.setattr(portlab_remote, "_collect", lambda _job_id: {"state": "accepted"})

    def run(argv, **kwargs):
        order.append("worker")
        assert kwargs.get("env") == {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": "/home/portlab", "LANG": "C.UTF-8"}
        assert url.encode() not in (kwargs.get("input") or b"")
        assert url not in json.dumps(argv)
        return SimpleNamespace(returncode=0)

    def connect(database_url):
        order.append("upload")
        assert database_url == url + "?sslmode=require"
        return _Connection()

    monkeypatch.setattr(portlab_remote.subprocess, "run", run)
    monkeypatch.setattr("harness.logstore._connect", connect)
    monkeypatch.setattr(portlab_remote, "urlopen", _record_deletes(deletes))

    def sleep(seconds):
        if "package-ready" in (job / "activity.log").read_text():
            (job / "pickup-acknowledged").write_text("ok")

    assert portlab_remote.supervise(JOB_ID, sleep=sleep, grace=15) == 0
    assert order == ["worker", "upload", "upload", "upload"]
    assert deletes
    activity = (job / "activity.log").read_text()
    assert "log upload complete" in activity
    assert url not in activity
    assert "secret@db.example" not in activity


def test_supervise_deletes_the_droplet_when_log_upload_fails(monkeypatch, tmp_path):
    job, secrets = _controller_job(tmp_path, monkeypatch)
    url = "postgresql://portlab:secret@db.example/portlab"
    (secrets / "database").write_text(url + "\n")
    (job / "request.json").write_text(json.dumps({"target": "sqlparse"}))
    (job / "remote-job.json").write_text(json.dumps({"project_id": "sample", "run_id": None, "state": "blocked"}))
    deletes = []
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(secrets))
    monkeypatch.setattr(portlab_remote, "_job", lambda _job_id: job)
    monkeypatch.setattr(portlab_remote, "_prepare_job",
                        lambda _job_id: {"state": "blocked", "run_id": None, "project_id": "sample"})
    monkeypatch.setattr(portlab_remote, "_collect", lambda _job_id: {"state": "blocked"})
    monkeypatch.setattr(portlab_remote.subprocess, "run",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("worker started")))
    monkeypatch.setattr("harness.logstore._connect", lambda database_url: (_ for _ in ()).throw(RuntimeError(database_url)))
    monkeypatch.setattr(portlab_remote, "urlopen", _record_deletes(deletes))

    assert portlab_remote.supervise(JOB_ID, sleep=lambda _seconds: None, grace=0) == 1

    assert deletes == [portlab_remote._DO_API + "/account/keys/17", portlab_remote._DO_API + "/droplets/23"]
    activity = (job / "activity.log").read_text()
    assert "log upload failed: RuntimeError" in activity
    assert "controller deleted droplet" in activity
    assert url not in activity


def test_supervise_deletes_the_droplet_after_upload_deadline_and_key_failure(monkeypatch, tmp_path):
    import threading
    job, secrets = _controller_job(tmp_path, monkeypatch)
    release = threading.Event()
    deletes, delays = [], []
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(secrets))
    monkeypatch.setattr(portlab_remote, "_job", lambda _job_id: job)
    monkeypatch.setattr(portlab_remote, "_prepare_job", lambda _job_id: {"state": "blocked"})
    monkeypatch.setattr(portlab_remote, "_collect", lambda _job_id: {"state": "blocked"})
    monkeypatch.setattr(portlab_remote, "_LOG_UPLOAD_TIMEOUT_SECONDS", .02)
    monkeypatch.setattr(portlab_remote, "upload_finished_run", lambda *args, **kwargs: release.wait(5))

    def delete(_token, path):
        deletes.append(path)
        if path.startswith("/account/keys/"):
            raise RuntimeError("key cleanup failed")

    monkeypatch.setattr(portlab_remote, "_delete_once", delete)
    try:
        assert portlab_remote.supervise(JOB_ID, sleep=delays.append, grace=10) == 1
    finally:
        release.set()
    assert delays[:2] == [5, 5]
    assert deletes == ["/account/keys/17"] * 3 + ["/droplets/23"]
    activity = (job / "activity.log").read_text()
    assert "log upload timed out" in activity
    assert "controller SSH key delete failed" in activity
    assert "controller deleted droplet" in activity


def test_supervise_uploads_and_deletes_after_the_pickup_grace(monkeypatch, tmp_path):
    job, secrets = _controller_job(tmp_path, monkeypatch)
    (secrets / "database").write_text("postgresql://portlab:secret@db.example/portlab\n")
    order = []
    slept = []
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(secrets))
    monkeypatch.setattr(portlab_remote, "_job", lambda _job_id: job)
    monkeypatch.setattr(portlab_remote, "_prepare_job",
                        lambda _job_id: {"state": "blocked", "run_id": None, "project_id": "sample"})
    monkeypatch.setattr(portlab_remote, "_collect", lambda _job_id: {"state": "blocked"})
    monkeypatch.setattr(portlab_remote.subprocess, "run",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("worker started")))

    def connect(_url):
        order.append("upload")
        return _Connection()

    monkeypatch.setattr("harness.logstore._connect", connect)
    monkeypatch.setattr(portlab_remote, "urlopen", _record_deletes(order))

    def sleep(seconds):
        slept.append(seconds)
        order.append("sleep")

    assert portlab_remote._PICKUP_GRACE_SECONDS == 120
    assert portlab_remote.supervise(JOB_ID, sleep=sleep, grace=120) == 0

    assert sum(slept) == 120
    assert order.index("upload") > order.index("sleep")
    assert any(isinstance(item, str) and item.startswith("https://") for item in order)
    assert order.index("upload") < next(index for index, item in enumerate(order) if isinstance(item, str) and item.startswith("https://"))
    assert not (job / "pickup-acknowledged").exists()


def test_supervise_pickup_acknowledgement_ends_the_wait_early(monkeypatch, tmp_path):
    job, secrets = _controller_job(tmp_path, monkeypatch)
    (secrets / "database").write_text("postgresql://portlab:secret@db.example/portlab\n")
    order = []
    slept = []
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(secrets))
    monkeypatch.setattr(portlab_remote, "_job", lambda _job_id: job)
    monkeypatch.setattr(portlab_remote, "_prepare_job",
                        lambda _job_id: {"state": "blocked", "run_id": None, "project_id": "sample"})
    monkeypatch.setattr(portlab_remote, "_collect", lambda _job_id: {"state": "blocked"})
    monkeypatch.setattr(portlab_remote.subprocess, "run",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("worker started")))

    def connect(_url):
        order.append("upload")
        return _Connection()

    monkeypatch.setattr("harness.logstore._connect", connect)
    monkeypatch.setattr(portlab_remote, "urlopen", _record_deletes(order))

    def sleep(seconds):
        slept.append(seconds)
        (job / "pickup-acknowledged").write_text("ok")

    assert portlab_remote.supervise(JOB_ID, sleep=sleep, grace=120) == 0

    assert sum(slept) == 5
    assert order[0] == "upload"
    assert any(isinstance(item, str) and "droplets/23" in item for item in order)


@pytest.mark.parametrize('failure', ['failed', 'timed_out', 'incomplete'])
def test_archive_outcome_survives_cleanup_and_late_upload_cannot_change_timeout(monkeypatch, tmp_path, failure):
    import threading
    job = tmp_path / 'job'
    job.mkdir()
    metadata = []
    release = threading.Event()
    done = threading.Event()
    monkeypatch.setattr('harness.logstore.write_archive_status',
        lambda job_id, state, status, attempt, **kw: metadata.append((status, kw.get('error_type'))))
    def upload(*args, **kwargs):
        if failure == 'failed':
            raise RuntimeError('secret provider body must not be published')
        if failure == 'timed_out':
            release.wait(2)
            done.set()
        else:
            (job / 'archive-manifest.json').write_text(json.dumps({'missing_evidence': ['samples']}))
        return True
    monkeypatch.setattr(portlab_remote, 'upload_finished_run', upload)
    monkeypatch.setattr(portlab_remote, '_LOG_UPLOAD_TIMEOUT_SECONDS', .03 if failure == 'timed_out' else 2)
    try:
        message, ok = portlab_remote._upload_with_deadline(job, JOB_ID, 'accepted')
        assert not ok
        assert json.loads((job / 'archive-status.json').read_text())['status'] == failure
        assert metadata[-1][0] == failure
        assert 'secret provider body' not in message
    finally:
        release.set()
    if failure == 'timed_out':
        assert done.wait(2)
        assert json.loads((job / 'archive-status.json').read_text())['status'] == 'timed_out'
        assert 'complete' not in [row[0] for row in metadata]
