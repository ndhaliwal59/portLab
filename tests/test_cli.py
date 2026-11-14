import os
from pathlib import Path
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
