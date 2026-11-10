import json
from pathlib import Path
from harness.cli import main
from harness.workflow import approve_guide, live_preflight
from harness.projects import approve_project_guide, live_preflight_project, prepare_project
import pytest


def test_port_without_live_never_instantiates_a_client(monkeypatch, capsys):
    import harness.llm
    monkeypatch.setattr(harness.llm, "AnthropicClient", lambda *_: (_ for _ in ()).throw(AssertionError("API client created")))
    assert main(["port", "netaddr.strategy"]) == 2
    assert "--live" in capsys.readouterr().out


def test_guide_approval_is_bound_to_content(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unused-test-value")
    (tmp_path / "PORTING.md").write_text("draft")
    with pytest.raises(ValueError, match="human review"):
        live_preflight(tmp_path)
    approve_guide(tmp_path, "Test reviewer")
    live_preflight(tmp_path)
    (tmp_path / "PORTING.md").write_text("changed")
    with pytest.raises(ValueError, match="human review"):
        live_preflight(tmp_path)


def test_key_is_required_before_live_calls(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with pytest.raises(ValueError, match="not configured"):
        live_preflight(tmp_path)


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


def test_optimize_without_live_does_not_create_client(monkeypatch, capsys):
    import harness.llm
    monkeypatch.setattr(harness.llm, "AnthropicClient", lambda *_: (_ for _ in ()).throw(AssertionError("API client created")))
    assert main(["optimize", "existing-run"]) == 2
    assert "--live" in capsys.readouterr().out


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
