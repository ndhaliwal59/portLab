from pathlib import Path
from types import SimpleNamespace
import io

from scripts import portlab_controller


JOB_ID = "abcdef012345"


def test_database_validation_before_harness_is_installed(monkeypatch):
    import builtins
    from harness.database_url import valid_database_url
    real_import = builtins.__import__

    def without_harness(name, *args, **kwargs):
        if name.startswith("harness"):
            raise ModuleNotFoundError(name)
        return real_import(name, *args, **kwargs)

    samples = [b"postgresql://host/db", "postgres://host/db", b"postgresql://",
               b"https://host/db", b"postgres://host/db\n", "postgres://界/db", None,
               b"postgres://" + b"x" * 16_000]
    expected = [valid_database_url(value) for value in samples]
    monkeypatch.setattr(builtins, "__import__", without_harness)
    assert [portlab_controller._database_url_is_valid(value) for value in samples] == expected


def test_controller_start_stages_both_credentials_and_unlinks_them(monkeypatch, tmp_path, capsys):
    credential_root = tmp_path / "credentials"
    job_root = tmp_path / "jobs"
    (job_root / JOB_ID).mkdir(parents=True)
    monkeypatch.setattr(portlab_controller, "CREDENTIAL_ROOT", credential_root)
    monkeypatch.setattr(portlab_controller, "JOB_ROOT", job_root)
    monkeypatch.setattr(portlab_controller, "LOCK_ROOT", tmp_path / "locks")
    monkeypatch.setattr(portlab_controller.os, "chown", lambda *_args: None)
    monkeypatch.setattr(portlab_controller.sys, "stdin",
                        SimpleNamespace(buffer=io.BytesIO(b"sk-worker-secret\ndop_v1_controller_secret\n")))
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[0].endswith("systemctl"):
            state = "inactive" if len([item for item in calls if item[0].endswith("systemctl")]) == 1 else "active"
            return SimpleNamespace(stdout=state + "\n")
        deepseek = credential_root / (JOB_ID + ".deepseek")
        token = credential_root / (JOB_ID + ".digitalocean")
        assert deepseek.read_text() == "sk-worker-secret\n"
        assert token.read_text() == "dop_v1_controller_secret\n"
        assert not any(b"dop_v1_controller_secret" in str(arg).encode() for arg in argv)
        (job_root / JOB_ID / "credential-ready").touch()
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(portlab_controller.subprocess, "run", run)

    assert portlab_controller.main(["start", JOB_ID]) == 0

    assert capsys.readouterr().out.strip() == "portlab-controller-" + JOB_ID
    assert not (credential_root / (JOB_ID + ".deepseek")).exists()
    assert not (credential_root / (JOB_ID + ".digitalocean")).exists()
    launch = next(item for item in calls if item[0].endswith("systemd-run"))
    assert "--property=LoadCredential=deepseek:" in " ".join(launch)
    assert "--property=LoadCredential=digitalocean:" in " ".join(launch)
    assert "--property=LoadCredential=database:" not in " ".join(launch)
    assert launch[-3:] == ["/usr/local/sbin/portlab-controller", "run", JOB_ID]


def test_controller_start_stages_a_database_credential_when_stdin_includes_one(monkeypatch, tmp_path, capsys):
    credential_root = tmp_path / "credentials"
    job_root = tmp_path / "jobs"
    (job_root / JOB_ID).mkdir(parents=True)
    monkeypatch.setattr(portlab_controller, "CREDENTIAL_ROOT", credential_root)
    monkeypatch.setattr(portlab_controller, "JOB_ROOT", job_root)
    monkeypatch.setattr(portlab_controller, "LOCK_ROOT", tmp_path / "locks")
    monkeypatch.setattr(portlab_controller.os, "chown", lambda *_args: None)
    url = b"postgresql://portlab:secret@db.example/portlab"
    monkeypatch.setattr(portlab_controller.sys, "stdin",
                        SimpleNamespace(buffer=io.BytesIO(b"sk-worker-secret\ndop_v1_controller_secret\n" + url + b"\n")))
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[0].endswith("systemctl"):
            state = "inactive" if len([item for item in calls if item[0].endswith("systemctl")]) == 1 else "active"
            return SimpleNamespace(stdout=state + "\n")
        database = credential_root / (JOB_ID + ".database")
        assert database.read_text() == url.decode() + "\n"
        assert all(url not in str(arg).encode() for arg in argv)
        (job_root / JOB_ID / "credential-ready").touch()
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(portlab_controller.subprocess, "run", run)

    assert portlab_controller.main(["start", JOB_ID]) == 0

    assert capsys.readouterr().out.strip() == "portlab-controller-" + JOB_ID
    assert not (credential_root / (JOB_ID + ".database")).exists()
    launch = next(item for item in calls if item[0].endswith("systemd-run"))
    assert any(arg.startswith("--property=LoadCredential=database:") for arg in launch)
    assert launch[-3:] == ["/usr/local/sbin/portlab-controller", "run", JOB_ID]


def test_controller_start_rejects_a_malformed_database_url(monkeypatch, tmp_path):
    import pytest
    credential_root = tmp_path / "credentials"
    job_root = tmp_path / "jobs"
    (job_root / JOB_ID).mkdir(parents=True)
    monkeypatch.setattr(portlab_controller, "CREDENTIAL_ROOT", credential_root)
    monkeypatch.setattr(portlab_controller, "JOB_ROOT", job_root)
    monkeypatch.setattr(portlab_controller, "LOCK_ROOT", tmp_path / "locks")
    monkeypatch.setattr(portlab_controller.os, "chown", lambda *_args: None)
    monkeypatch.setattr(portlab_controller.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(
        b"sk-worker-secret\ndop_v1_controller_secret\nnot-a-database\n")))
    monkeypatch.setattr(portlab_controller.subprocess, "run",
                        lambda argv, **_kwargs: SimpleNamespace(stdout="inactive\n"))

    with pytest.raises(SystemExit, match="database URL"):
        portlab_controller.main(["start", JOB_ID])
    assert not credential_root.exists()


def test_confirm_credentials_allows_a_missing_database_url(monkeypatch, tmp_path):
    root = tmp_path / "credentials"
    root.mkdir()
    (root / "deepseek").write_text("sk-worker-secret\n")
    (root / "digitalocean").write_text("dop_v1_controller_secret\n")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(root))
    monkeypatch.setattr(portlab_controller, "JOB_ROOT", tmp_path / "jobs")

    assert portlab_controller._confirm_credentials(JOB_ID) is None
    assert (tmp_path / "jobs" / JOB_ID / "credential-ready").is_file()


def test_confirm_credentials_rejects_a_bad_database_url(monkeypatch, tmp_path):
    import pytest
    root = tmp_path / "credentials"
    root.mkdir()
    (root / "deepseek").write_text("sk-worker-secret\n")
    (root / "digitalocean").write_text("dop_v1_controller_secret\n")
    (root / "database").write_text("http://not-postgres\n")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(root))
    monkeypatch.setattr(portlab_controller, "JOB_ROOT", tmp_path / "jobs")

    with pytest.raises(SystemExit, match="database"):
        portlab_controller._confirm_credentials(JOB_ID)


def test_controller_start_returns_an_active_unit_without_reading_credentials(
        monkeypatch, tmp_path, capsys):
    credential_root = tmp_path / "credentials"
    job_root = tmp_path / "jobs"
    (job_root / JOB_ID).mkdir(parents=True)
    monkeypatch.setattr(portlab_controller, "CREDENTIAL_ROOT", credential_root)
    monkeypatch.setattr(portlab_controller, "JOB_ROOT", job_root)
    monkeypatch.setattr(portlab_controller, "LOCK_ROOT", tmp_path / "locks")
    monkeypatch.setattr(portlab_controller.sys, "stdin",
                        SimpleNamespace(buffer=io.BytesIO(b"")))
    calls = []
    monkeypatch.setattr(portlab_controller.subprocess, "run",
                        lambda argv, **_kwargs: calls.append(argv) or SimpleNamespace(stdout="active\n"))

    assert portlab_controller.main(["start", JOB_ID]) == 0

    assert capsys.readouterr().out.strip() == "portlab-controller-" + JOB_ID
    assert len(calls) == 1
    assert not credential_root.exists()


def test_controller_start_rejects_a_missing_token(monkeypatch, tmp_path):
    import pytest
    credential_root = tmp_path / "credentials"
    job_root = tmp_path / "jobs"
    (job_root / JOB_ID).mkdir(parents=True)
    monkeypatch.setattr(portlab_controller, "CREDENTIAL_ROOT", credential_root)
    monkeypatch.setattr(portlab_controller, "JOB_ROOT", job_root)
    monkeypatch.setattr(portlab_controller, "LOCK_ROOT", tmp_path / "locks")
    monkeypatch.setattr(portlab_controller.os, "chown", lambda *_args: None)
    monkeypatch.setattr(portlab_controller.sys, "stdin",
                        SimpleNamespace(buffer=io.BytesIO(b"not-a-key\n")))
    monkeypatch.setattr(portlab_controller.subprocess, "run",
                        lambda argv, **_kwargs: SimpleNamespace(stdout="inactive\n"))

    with pytest.raises(SystemExit, match="DeepSeek"):
        portlab_controller.main(["start", JOB_ID])
    assert not credential_root.exists()


def test_controller_activity_returns_only_the_new_suffix(monkeypatch, tmp_path, capsys):
    job_root = tmp_path / "jobs"
    job = job_root / JOB_ID
    job.mkdir(parents=True)
    (job / "activity.log").write_bytes(b"one\ntwo\n")
    monkeypatch.setattr(portlab_controller, "JOB_ROOT", job_root)

    assert portlab_controller.main(["activity", JOB_ID, "4"]) == 0
    assert capsys.readouterr().out == "two\n"
