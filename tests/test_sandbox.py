from pathlib import Path
import platform
import shutil
import time
import pytest
from harness.runtime import ROOT, clean_env
from harness.sandbox import Jail, LinuxSandbox, MacSandbox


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


def test_read_of_declared_new_output_is_actionable_without_creating_it(tmp_path):
    (tmp_path / "allowed").mkdir()
    jail = Jail(tmp_path, ["allowed"], ["allowed/new.rs"])
    for _ in range(3):
        result = jail.read("allowed/new.rs")
        assert result["exists"] is False and result["new_output"] is True
        assert "write_file" in result["detail"]
        assert not (tmp_path / "allowed/new.rs").exists()
    jail.write("allowed/new.rs", "// implementation\n")
    assert jail.read("allowed/new.rs")["content"] == "// implementation\n"


def test_missing_readonly_and_out_of_scope_files_remain_errors(tmp_path):
    jail = Jail(tmp_path, ["allowed"], ["allowed/new.rs"])
    with pytest.raises(FileNotFoundError):
        jail.read("allowed/reference.rs")
    with pytest.raises(PermissionError):
        jail.read("elsewhere/new.rs")
    (tmp_path / "allowed").mkdir()
    (tmp_path / "allowed/new.rs").symlink_to(tmp_path / "absent")
    with pytest.raises(PermissionError):
        jail.read("allowed/new.rs")


def test_exact_patch_is_scoped_and_requires_one_match(tmp_path):
    target = tmp_path / "allowed/output.py"
    target.parent.mkdir()
    target.write_text("def value(x):\n    return x + 1\n")
    jail = Jail(tmp_path, ["allowed"], ["allowed/output.py"])
    result = jail.replace("allowed/output.py", "return x + 1", "return x + 2")
    assert result["replacements"] == 1
    assert target.read_text() == "def value(x):\n    return x + 2\n"
    with pytest.raises(ValueError, match="exactly once"):
        jail.replace("allowed/output.py", "\n", "pass")
    with pytest.raises(PermissionError):
        jail.replace("allowed/other.py", "x", "y")


def test_ranged_read_returns_hash_and_continuation_for_large_file(tmp_path):
    target = tmp_path / "allowed/large.txt"
    target.parent.mkdir()
    target.write_text("one\ntwo\nthree\nfour\n")
    result = Jail(tmp_path, ["allowed"], [], max_bytes=5).read(
        "allowed/large.txt", start_line=2, max_lines=2)
    assert result["content"] == "two\n"
    assert result["truncated"] is True
    assert result["next_line"] == 3
    assert result["total_lines"] == 4
    assert len(result["sha256"]) == 64


def test_environment_is_allowlisted(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "hidden")
    monkeypatch.setenv("CUSTOM_SECRET", "hidden")
    monkeypatch.setenv("RUSTC_WRAPPER", "/tmp/hostile")
    assert not {"DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY", "CUSTOM_SECRET", "RUSTC_WRAPPER"}.intersection(clean_env())


def test_linux_sandbox_passes_only_its_explicit_pythonpath(tmp_path):
    sandbox = object.__new__(LinuxSandbox)
    sandbox.root = tmp_path
    sandbox.bwrap = "/usr/bin/bwrap"
    sandbox.scratch = tmp_path / "scratch"
    sandbox.scratch.mkdir()
    sandbox.home = sandbox.scratch / "home"
    sandbox.home.mkdir()
    sandbox.mounts = [tmp_path]
    sandbox.writable_files = []
    sandbox.env = {"PYTHONPATH": "/reference/src:/scratch/deps:/opt/portlab",
                   "DEEPSEEK_API_KEY": "never-copy"}
    sandbox.env_overrides = {}
    argv = sandbox._argv(["python", "-m", "harness.project_profile"])
    assert "--new-session" not in argv
    assert "PYTHONPATH" in argv
    assert "/reference/src:/scratch/deps:/opt/portlab" in argv
    assert "DEEPSEEK_API_KEY" not in argv
    assert "never-copy" not in argv


def test_linux_sandbox_mounts_alternatives_for_cc_symlink(tmp_path, monkeypatch):
    sandbox = object.__new__(LinuxSandbox)
    sandbox.root = tmp_path
    sandbox.bwrap = "/usr/bin/bwrap"
    sandbox.scratch = tmp_path / "scratch"
    sandbox.scratch.mkdir()
    sandbox.home = sandbox.scratch / "home"
    sandbox.home.mkdir()
    sandbox.mounts = [tmp_path]
    sandbox.writable_files = []
    sandbox.env = {}
    sandbox.env_overrides = {}
    original_exists = Path.exists

    def exists(path):
        if str(path) == "/etc/alternatives":
            return True
        return original_exists(path)

    monkeypatch.setattr(Path, "exists", exists)
    argv = sandbox._argv(["/usr/bin/cc", "--version"])
    index = argv.index("/etc/alternatives")
    assert argv[index - 1] == "--ro-bind"


@pytest.mark.skipif(__import__('platform').system() != 'Darwin', reason='macOS sandbox integration')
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


@pytest.mark.skipif(platform.system() != "Linux" or not shutil.which("bwrap"), reason="Linux Bubblewrap integration")
def test_linux_sandbox_keeps_tmp_task_roots_read_only(tmp_path):
    sandbox = LinuxSandbox(tmp_path, [tmp_path], [], tmp_path / "scratch")
    sandbox.preflight()


@pytest.mark.skipif(platform.system() != "Linux" or not shutil.which("bwrap"), reason="Linux Bubblewrap integration")
def test_linux_sandbox_timeout_kills_child_processes(tmp_path):
    sandbox = LinuxSandbox(tmp_path, [tmp_path], [], tmp_path / "scratch")
    marker = sandbox.scratch / "child-finished-after-timeout"
    child_code = "import pathlib,sys,time; time.sleep(2); pathlib.Path(sys.argv[1]).write_text('late')"
    parent_code = ("import subprocess,sys,time; "
                   "subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2]]); "
                   "time.sleep(30)")
    result = sandbox.run([str(ROOT / ".venv/bin/python"), "-c", parent_code,
                          child_code, str(marker)], timeout=1)
    assert result.timed_out is True
    time.sleep(2.3)
    assert not marker.exists(), "sandbox child survived the controller timeout"
