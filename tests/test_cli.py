import json
import os
from pathlib import Path
from types import SimpleNamespace
from harness import project_run_state as workflow_state
from harness.cli import main
from harness.projects import approve_project_guide, live_preflight_project, prepare_project
import pytest


def test_accelerate_without_live_never_instantiates_a_client(monkeypatch, capsys):
    import harness.llm
    monkeypatch.setattr(harness.llm, "AnthropicClient", lambda *_: (_ for _ in ()).throw(AssertionError("API client created")))
    assert main(["accelerate", "sample-1234567890"]) == 2
    assert "--live" in capsys.readouterr().out


def test_generic_project_live_gate_is_bound_to_approved_guide(tmp_path, monkeypatch):
    source = tmp_path / "demo"
    (source / "demo").mkdir(parents=True)
    (source / "demo/__init__.py").write_text("def value(): return 1\n")
    spec = prepare_project(str(source), root=tmp_path / "controller")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unused-test-value")
    with pytest.raises(ValueError, match="review this project's exact"):
        live_preflight_project(spec.id, tmp_path / "controller")
    approve_project_guide(spec.id, "Test reviewer", tmp_path / "controller")
    with pytest.raises(ValueError, match="resolve the project's build and test dependencies"):
        live_preflight_project(spec.id, tmp_path / "controller")
    (Path(spec.root) / spec.guide).write_text("changed\n")
    with pytest.raises(ValueError, match="optimization guide changed"):
        live_preflight_project(spec.id, tmp_path / "controller")


def test_env_file_wires_digitalocean_and_deepseek_names(tmp_path, monkeypatch):
    from harness.runtime import load_local_env
    monkeypatch.delenv("DIGITAL_OCEAN_TOKEN", raising=False)
    monkeypatch.delenv("DIGITALOCEAN_TOKEN", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    (tmp_path / ".env").write_text(
        'DIGITAL_OCEAN_TOKEN=do-test-token\nDEEPSEEK_API_KEY="sk-test-key"\n'
        'DATABASE_URL=postgresql://portlab:secret@db.example/portlab\n')

    load_local_env(tmp_path)

    assert os.environ["DIGITAL_OCEAN_TOKEN"] == "do-test-token"
    assert os.environ["DIGITALOCEAN_TOKEN"] == "do-test-token"
    assert os.environ["DEEPSEEK_API_KEY"] == "sk-test-key"
    assert os.environ["DATABASE_URL"] == "postgresql://portlab:secret@db.example/portlab"


def test_init_command_uses_the_library_name(monkeypatch, capsys):
    from harness import cloud
    monkeypatch.setattr(cloud, "init", lambda library, **kwargs: {"library": library, "version": kwargs.get("version"), "status": "controller_started"})

    assert main(["init", "sqlparse", "--version", "0.5.3"]) == 0
    output = capsys.readouterr().out
    assert '"library": "sqlparse"' in output
    assert '"version": "0.5.3"' in output
    assert '"status": "controller_started"' in output


def test_init_forwards_explicit_test_profile(monkeypatch, capsys):
    from harness import cloud
    calls = {}
    monkeypatch.setattr(cloud, "init", lambda library, **kwargs:
                        calls.update(library=library, **kwargs) or {"status": "controller_started"})
    adapter = Path("tests/fixtures/construct/adapter.json")
    assert main(["init", "construct", "--version", "2.10.70",
                 "--adapter", str(adapter),
                 "--test-profile", "portlab:construct-tests"]) == 0
    assert calls["library"] == "construct"
    assert calls["test_profile"] == "portlab:construct-tests"
    assert calls["adapter"] == adapter


def test_init_forwards_stop_after_discovery(monkeypatch, capsys):
    from harness import cloud
    calls = {}
    monkeypatch.setattr(cloud, "init",
                        lambda library, **kwargs: calls.update(library=library, **kwargs) or
                        {"library": library, "status": "destroyed", "workflow_status": "discovery_complete"})

    assert main(["init", "parsimonious", "--stop-after-discovery"]) == 0
    assert calls["library"] == "parsimonious"
    assert calls.get("stop_after_discovery") is True
    assert '"workflow_status": "discovery_complete"' in capsys.readouterr().out


def test_init_forwards_direct_target_manifest(monkeypatch, tmp_path, capsys):
    from harness import cloud
    path = tmp_path / "target.json"
    calls = {}
    monkeypatch.setattr(cloud, "init", lambda library, **kwargs: calls.update(library=library, **kwargs) or
                        {"status": "controller_started"})

    assert main(["init", "simplejson", "--target-workload", str(path)]) == 0
    assert calls["target_workload"] == path
    assert '"status": "controller_started"' in capsys.readouterr().out


def test_init_forwards_explicit_worker_config(monkeypatch, tmp_path):
    from harness import cloud
    path = tmp_path / "worker.toml"
    calls = {}
    monkeypatch.setattr("harness.cli.load_config", lambda received: {"cloud": {"region": "tor1"}})
    monkeypatch.setattr(cloud, "init", lambda library, **kwargs: calls.update(kwargs) or
                        {"status": "controller_started"})

    assert main(["--config", str(path), "init", "pypng"]) == 0
    assert calls["worker_config"] == path
    assert calls["settings"] == {"region": "tor1"}


def test_test_discovery_stays_local(monkeypatch, capsys):
    from harness import cloud, project_workflow
    calls = {}
    config = {"limits": {"command_timeout": 17}}
    monkeypatch.setattr("harness.cli.load_config", lambda path: config)
    monkeypatch.setattr(cloud, "init", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("droplet")))
    monkeypatch.setattr(project_workflow, "run_local_discovery",
                        lambda library, **kwargs: calls.update(library=library, **kwargs) or
                        {"library": library, "state": "discovery_complete",
                         "discovery": {"state": "discovery_complete", "tasks": []}})

    assert main(["test-discovery", "mistune", "--version", "3.1.0"]) == 0
    assert calls == {"library": "mistune", "version": "3.1.0", "output": None, "config": config}
    assert '"state": "discovery_complete"' in capsys.readouterr().out
    assert main(["test-discovery", "mistune", "--workload", "workloads.json"]) == 0
    assert calls["workload"] == Path("workloads.json")


def test_local_discovery_deletes_checkout_and_keeps_output(tmp_path, monkeypatch):
    from harness import projects, project_workflow

    seen = {}

    def prepare(target, **kwargs):
        root = kwargs["root"]
        assert kwargs["discovery_only"] is True
        seen["workspace"] = root
        checkout = root / "runs" / "projects" / "mistune-src"
        checkout.mkdir(parents=True)
        (checkout / "mistune.py").write_text("def render(text):\n    return text\n")
        return SimpleNamespace(id="mistune-src", name="mistune", version="3.1.0", source_hash="abc",
                               contract={"dependencies": {}}, environment_lock=None, workload=None)

    def resolve(project_id, root):
        assert root == seen["workspace"]
        assert (root / "runs" / "projects" / "mistune-src" / "mistune.py").is_file()
        return SimpleNamespace(id=project_id, name="mistune", version="3.1.0", source_hash="abc",
                               configuration_hash="config",
                               contract={"dependencies": {}}, environment_lock={"sha256": "lock"},
                               workload="runs/controller/workloads/hash.json")

    def execute(spec, run_id, client, store, config):
        async def _result():
            assert client is None
            assert seen["workspace"].is_dir()
            return {"state": "discovery_complete", "run_id": run_id, "tasks": [{"id": "render"}]}
        return _result()

    monkeypatch.setattr(projects, "prepare_project", prepare)
    monkeypatch.setattr(projects, "resolve_project_environment", resolve)
    monkeypatch.setattr(workflow_state, "create_project_run",
                        lambda spec, store, **kwargs: "run123" if kwargs.get("stop_after_discovery") else None)
    monkeypatch.setattr(project_workflow, "execute_project_run", execute)

    result = project_workflow.run_local_discovery("mistune", root=tmp_path, config={})

    output = tmp_path / "runs" / "discovery" / "mistune-3.1.0.json"
    assert not seen["workspace"].exists()
    assert output.is_file()
    assert json.loads(output.read_text())["discovery"]["tasks"] == [{"id": "render"}]
    assert result["output_path"] == "runs/discovery/mistune-3.1.0.json"
    assert result["configuration_hash"] == "config"
    assert result["state"] == "discovery_complete"


def test_local_discovery_deletes_checkout_when_discovery_fails(tmp_path, monkeypatch):
    from harness import projects, project_workflow

    seen = {}

    def prepare(target, **kwargs):
        root = kwargs["root"]
        seen["workspace"] = root
        (root / "library").mkdir()
        raise ValueError("boom")

    monkeypatch.setattr(projects, "prepare_project", prepare)

    with pytest.raises(ValueError, match="boom"):
        project_workflow.run_local_discovery("mistune", root=tmp_path, config={})

    assert not seen["workspace"].exists()
    assert not (tmp_path / "runs" / "discovery").exists()


def test_cloud_run_forwards_selected_test_profile(monkeypatch, capsys):
    from harness import cloud
    calls = {}
    monkeypatch.setattr(cloud, "run", lambda *args, **kwargs:
                        calls.update(target=args[0], **kwargs) or {"dry_run": True})

    assert main(["cloud", "run", "sqlparse", "--version", "0.6.0",
                 "--test-profile", "optional-dependencies:dev", "--dry-run"]) == 0
    assert calls["target"] == "sqlparse"
    assert calls["test_profile"] == "optional-dependencies:dev"
    assert calls["dry_run"] is True
    assert '"dry_run": true' in capsys.readouterr().out
