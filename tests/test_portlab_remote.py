import hashlib
import json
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
    monkeypatch.setattr(cli, "main", lambda argv: 0)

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
    monkeypatch.setattr(cli, "main", lambda _argv: 1)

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

        def events(self, run_id):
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


def test_prepare_profiles_with_default_worker_config(monkeypatch, tmp_path):
    job_id = JOB_ID
    job = tmp_path / "job"
    job.mkdir()
    (job / "request.json").write_text(json.dumps({
        "target": "sample", "test_profile": "optional-dependencies:test"}))
    spec = SimpleNamespace(id="sample-project", environment_lock={"locked": True},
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
