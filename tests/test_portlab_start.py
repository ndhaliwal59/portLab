from pathlib import Path
from types import SimpleNamespace
import io
import threading
from concurrent.futures import ThreadPoolExecutor

from scripts import portlab_start


JOB_ID = "abcdef012345"
RUN_ID = "123456abcdef"


def test_start_replaces_stale_credential_after_inactive_interrupted_launch(
        monkeypatch, tmp_path, capsys):
    credential_root = tmp_path / "credentials"
    credential_root.mkdir()
    job_root = tmp_path / "jobs"
    (job_root / JOB_ID).mkdir(parents=True)
    staged = credential_root / (JOB_ID + ".deepseek")
    staged.write_text("stale-secret")
    monkeypatch.setattr(portlab_start, "CREDENTIAL_ROOT", credential_root)
    monkeypatch.setattr(portlab_start, "JOB_ROOT", job_root)
    monkeypatch.setattr(portlab_start, "LOCK_ROOT", tmp_path / "locks")
    monkeypatch.setattr(portlab_start, "PRIVATE_ROOT", tmp_path / "private")
    monkeypatch.setattr(portlab_start.os, "chown", lambda *_args: None)
    monkeypatch.setattr(portlab_start.sys, "stdin",
                        SimpleNamespace(buffer=io.BytesIO(b"sk-fresh-secret\n")))
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[0].endswith("systemctl"):
            state = "inactive" if len([c for c in calls if c[0].endswith("systemctl")]) == 1 else "active"
            return SimpleNamespace(stdout=state + "\n")
        (job_root / JOB_ID / "credential-ready").touch()
        directory = next(arg.split("CREDENTIALS_DIRECTORY=", 1)[1] for arg in argv
                         if "CREDENTIALS_DIRECTORY=" in arg)
        assert (Path(directory) / "deepseek").read_text() == "sk-fresh-secret\n"
        assert "--property=InaccessiblePaths=/run/credentials" not in argv
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(portlab_start.subprocess, "run", run)

    assert portlab_start.main([JOB_ID, RUN_ID, "live"]) == 0

    assert capsys.readouterr().out.strip() == "portlab-job-" + JOB_ID
    assert not staged.exists()
    assert len([c for c in calls if c[0].endswith("systemctl")]) == 2
    assert any(c[0].endswith("systemd-run") for c in calls)
    launch = next(c for c in calls if str(c[0]).endswith("systemd-run"))
    assert any(arg.startswith("--property=Environment=CREDENTIALS_DIRECTORY=") for arg in launch)
    assert "--property=InaccessiblePaths=/run/credentials" not in launch


def test_start_returns_existing_active_unit_without_relaunch_or_credential(
        monkeypatch, tmp_path, capsys):
    credential_root = tmp_path / "credentials"
    job_root = tmp_path / "jobs"
    (job_root / JOB_ID).mkdir(parents=True)
    monkeypatch.setattr(portlab_start, "CREDENTIAL_ROOT", credential_root)
    monkeypatch.setattr(portlab_start, "JOB_ROOT", job_root)
    monkeypatch.setattr(portlab_start, "LOCK_ROOT", tmp_path / "locks")
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(stdout="active\n")

    monkeypatch.setattr(portlab_start.subprocess, "run", run)

    assert portlab_start.main([JOB_ID, RUN_ID, "live"]) == 0

    assert capsys.readouterr().out.strip() == "portlab-job-" + JOB_ID
    assert len(calls) == 1
    assert calls[0][0].endswith("systemctl")
    assert not credential_root.exists()


def test_concurrent_start_requests_are_serialized_by_remote_lock(monkeypatch, tmp_path):
    credential_root = tmp_path / "credentials"
    lock_root = tmp_path / "locks"
    job_root = tmp_path / "jobs"
    (job_root / JOB_ID).mkdir(parents=True)
    monkeypatch.setattr(portlab_start, "CREDENTIAL_ROOT", credential_root)
    monkeypatch.setattr(portlab_start, "JOB_ROOT", job_root)
    monkeypatch.setattr(portlab_start, "LOCK_ROOT", lock_root)
    monkeypatch.setattr(portlab_start, "PRIVATE_ROOT", tmp_path / "private")
    monkeypatch.setattr(portlab_start.os, "chown", lambda *_args: None)
    monkeypatch.setattr(portlab_start.sys, "stdin",
                        SimpleNamespace(buffer=io.BytesIO(b"sk-test-secret\n")))
    launch_started = threading.Event()
    allow_launch = threading.Event()
    active = False
    calls = []
    state_lock = threading.Lock()

    def run(argv, **kwargs):
        nonlocal active
        calls.append(argv)
        if argv[0].endswith("systemctl"):
            with state_lock:
                state = "active" if active else "inactive"
            return SimpleNamespace(stdout=state + "\n")
        launch_started.set()
        assert allow_launch.wait(timeout=5)
        (job_root / JOB_ID / "credential-ready").touch()
        with state_lock:
            active = True
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(portlab_start.subprocess, "run", run)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(portlab_start.main, [JOB_ID, RUN_ID, "live"])
        assert launch_started.wait(timeout=5)
        second = pool.submit(portlab_start.main, [JOB_ID, RUN_ID, "live"])
        allow_launch.set()
        assert first.result(timeout=5) == 0
        assert second.result(timeout=5) == 0

    assert len([call for call in calls if call[0].endswith("systemd-run")]) == 1
    assert not (credential_root / (JOB_ID + ".deepseek")).exists()
