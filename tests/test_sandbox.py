from pathlib import Path
import pytest
from harness.runtime import ROOT, clean_env
from harness.sandbox import Checks, Jail, MacSandbox


@pytest.mark.parametrize("path", ["../escape", "/etc/passwd", "a/../../escape", ".git/config", "x\\y"])
def test_path_escapes(tmp_path, path):
    jail = Jail(tmp_path, ["allowed"], ["allowed/output"])
    with pytest.raises((PermissionError, ValueError)):
        jail.read(path)


def test_symlink_and_write_limit(tmp_path):
    (tmp_path / "allowed").mkdir()
    (tmp_path / "allowed/link").symlink_to("/etc/passwd")
    jail = Jail(tmp_path, ["allowed"], ["allowed/link", "allowed/output"], max_bytes=3)
    with pytest.raises(PermissionError):
        jail.write("allowed/link", "bad")
    with pytest.raises(ValueError):
        jail.write("allowed/output", "four")
    jail.write("allowed/output", "ok")
    assert jail.read("allowed/output")["content"] == "ok"


def test_environment_is_allowlisted(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "hidden")
    monkeypatch.setenv("CUSTOM_SECRET", "hidden")
    monkeypatch.setenv("RUSTC_WRAPPER", "/tmp/hostile")
    assert not {"DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY", "CUSTOM_SECRET", "RUSTC_WRAPPER"}.intersection(clean_env())


def test_command_templates_reject_shell_and_foreign_selector(tmp_path):
    checks = Checks(tmp_path, None, ["work/netaddr/tests/test_netaddr.py"])
    for command, selector in [("git push", None), ("check", "--config=evil"), ("mapped_tests", "../../x"), ("mapped_tests", "-k pass")]:
        with pytest.raises(ValueError):
            checks.run(command, selector)


def test_real_mac_sandbox(tmp_path):
    allowed = tmp_path / "readable"
    allowed.write_text("allowed")
    denied = tmp_path / "private"
    denied.write_text("secret")
    sandbox = MacSandbox(ROOT, [allowed], [], tmp_path / "scratch")
    sandbox.preflight()
    code = f'''import os,socket,pathlib
assert 'DEEPSEEK_API_KEY' not in os.environ
assert pathlib.Path({str(allowed)!r}).read_text() == 'allowed'
try: pathlib.Path({str(denied)!r}).read_text()
except PermissionError: pass
else: raise AssertionError('private read allowed')
try: pathlib.Path({str(allowed)!r}).write_text('changed')
except PermissionError: pass
else: raise AssertionError('source write allowed')
try: socket.socket().connect(('127.0.0.1',9))
except PermissionError: pass
else: raise AssertionError('network allowed')
print('isolated')
'''
    result = sandbox.run([str(ROOT / ".venv/bin/python"), "-c", code])
    assert result.returncode == 0, result.output
