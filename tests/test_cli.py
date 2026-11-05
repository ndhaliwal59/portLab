import json
from harness.cli import main
from harness.workflow import approve_guide, live_preflight
import pytest


def test_port_without_live_never_instantiates_a_client(monkeypatch, capsys):
    import harness.llm
    monkeypatch.setattr(harness.llm, "AnthropicClient", lambda *_: (_ for _ in ()).throw(AssertionError("API client created")))
    assert main(["port", "netaddr.strategy"]) == 2
    assert "--live" in capsys.readouterr().out


def test_guide_approval_is_bound_to_content(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "unused-test-value")
    (tmp_path / "PORTING.md").write_text("draft")
    with pytest.raises(ValueError, match="human review"):
        live_preflight(tmp_path)
    approve_guide(tmp_path, "Test reviewer")
    live_preflight(tmp_path)
    (tmp_path / "PORTING.md").write_text("changed")
    with pytest.raises(ValueError, match="human review"):
        live_preflight(tmp_path)


def test_key_is_required_before_live_calls(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(ValueError, match="not configured"):
        live_preflight(tmp_path)


def test_optimize_without_live_does_not_create_client(monkeypatch, capsys):
    import harness.llm
    monkeypatch.setattr(harness.llm, "AnthropicClient", lambda *_: (_ for _ in ()).throw(AssertionError("API client created")))
    assert main(["optimize", "existing-run"]) == 2
    assert "--live" in capsys.readouterr().out
