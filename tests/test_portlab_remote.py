import json

from harness import cli, portlab_remote, store


JOB_ID = "abcdef012345"
RUN_ID = "123456abcdef"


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


def test_collect_evidence_preserves_logs_and_omits_sandbox_scratch(tmp_path):
    source = tmp_path / "source"
    (source / "sandbox/rustup/toolchains").mkdir(parents=True)
    (source / "sandbox/rustup/toolchains/cache").write_text("reusable toolchain")
    (source / "check.log").write_text("compiler output")
    destination = tmp_path / "destination"

    portlab_remote._copy_worker_evidence(source, destination)

    assert (destination / "check.log").read_text() == "compiler output"
    assert not (destination / "sandbox").exists()
