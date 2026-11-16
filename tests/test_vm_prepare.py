"""Offline checks for uv resolution, split suite evidence, and timeout progress."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import zipfile

import pytest

from harness.project_build import BuildBlocker
from harness.runtime import ROOT


def _pylock(path, url, digest, *, extra=""):
    path.write_text(
        'lock-version = "1.0"\n'
        "[[packages]]\n"
        'name = "demo"\n'
        'version = "1.0.0"\n'
        f"{extra}"
        "wheels = [{ url = " + json.dumps(url) + ", hashes = { sha256 = " + json.dumps(digest) + " } }]\n"
    )


def test_uv_resolution_rejects_incompatible_hashed_and_source_dependencies(tmp_path):
    from harness import project_build
    with pytest.raises(BuildBlocker, match="incompatible-wheel"):
        project_build._compatible_wheel({"name": "demo", "wheels": [{
            "url": "https://example.test/demo-1.0.0-cp312-cp312-win_amd64.whl",
            "hashes": {"sha256": "a" * 64}}]})
    for package in (
        {"name": "demo", "vcs": "git", "wheels": []},
        {"name": "demo", "path": "/tmp/demo", "wheels": []},
        {"name": "demo", "url": "https://example.test/demo.tar.gz", "wheels": []},
        {"name": "demo", "wheels": []},
    ):
        with pytest.raises(BuildBlocker, match="source-dependency-forbidden"):
            project_build._compatible_wheel(package)
    blob = tmp_path / "demo-1.0.0-py3-none-any.whl"
    blob.write_bytes(b"not-the-locked-bytes")
    pylock = tmp_path / "pylock.toml"
    _pylock(pylock, blob.as_uri(), "0" * 64)
    with pytest.raises(BuildBlocker, match="dependency-hash-mismatch"):
        project_build._materialize_pylock(pylock, tmp_path / "wheels")


def test_private_test_environments_use_separate_uv_caches(tmp_path):
    from harness.project_build import isolated_environment

    class Sandbox:
        def __init__(self, scratch):
            self.scratch = scratch
            self.calls = []

        def run(self, argv, **kwargs):
            self.calls.append(kwargs["extra_env"]["UV_CACHE_DIR"])
            return type("Result", (), {"returncode": 0, "timed_out": False, "output": ""})()

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    sandbox = Sandbox(scratch)
    wheel = tmp_path / "demo-1.0.0-py3-none-any.whl"
    wheel.write_bytes(b"wheel")
    isolated_environment(scratch, [wheel], sandbox, name="alpha")
    isolated_environment(scratch, [wheel], sandbox, name="beta")
    assert sandbox.calls[0] != sandbox.calls[1]
    assert Path(sandbox.calls[0]).name == "alpha-cache"
    assert Path(sandbox.calls[1]).name == "beta-cache"


def _suite_request(tmp_path, runner, filename, mode):
    progress = tmp_path / f"{runner}-{mode}.progress.json"
    request = tmp_path / f"{runner}-{mode}.json"
    output = tmp_path / f"{runner}-{mode}-result.json"
    request.write_text(json.dumps({
        "installed_site": str(tmp_path), "suite_root": str(tmp_path), "modules": [],
        "runner": runner, "files": [str(filename)], "instrumentation": mode,
        "progress_file": str(progress),
        "arguments": ["-q", "-c", "/dev/null", "--rootdir", str(tmp_path), str(filename)],
    }))
    return request, output, progress


@pytest.mark.parametrize("runner", ["pytest", "unittest", "doctest"])
@pytest.mark.parametrize("mode", ["none", "cprofile", "tracemalloc"])
def test_suite_modes_keep_correctness_profiles_and_allocations_separate(tmp_path, runner, mode):
    if runner == "pytest":
        body = "def test_add():\n    assert 1 + 1 == 2\n"
    elif runner == "unittest":
        body = ("import unittest\n"
                "class Addition(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(1 + 1, 2)\n")
    else:
        body = ('def add(left, right):\n'
                '    """Add two numbers.\n\n'
                '    >>> add(1, 1)\n'
                '    2\n'
                '    """\n'
                '    return left + right\n')
    filename = tmp_path / ("test_add.py" if runner != "doctest" else "sample.py")
    filename.write_text(body)
    request, output, progress = _suite_request(tmp_path, runner, filename, mode)
    result = subprocess.run([sys.executable, "-I", str(ROOT / "harness/project_test_runner.py"),
                             str(request), str(output)], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    evidence = json.loads(output.read_text())
    assert evidence["passed"] is True
    assert evidence["instrumentation_mode"] == mode
    assert evidence["provenance"] == {}
    assert progress.is_file()
    if mode == "cprofile":
        assert evidence.get("allocation_sites") == []
        assert evidence.get("test_profiles") or evidence.get("hotspots") or evidence.get("import_profile")
    if mode == "tracemalloc":
        assert evidence.get("hotspots") == []
        assert "peak_python_bytes" in evidence
        assert isinstance(evidence.get("allocation_sites"), list)


def test_cprofile_records_a_profiler_conflict(tmp_path):
    filename = tmp_path / "test_conflict.py"
    filename.write_text("import sys\nsys.setprofile(lambda *args: None)\n\ndef test_ok():\n    assert True\n")
    request, output, _progress = _suite_request(tmp_path, "pytest", filename, "cprofile")
    result = subprocess.run([sys.executable, "-I", str(ROOT / "harness/project_test_runner.py"),
                             str(request), str(output)], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    evidence = json.loads(output.read_text())
    assert result.returncode == 0, result.stderr
    assert any(item.get("code") == "profiler_conflict" for item in evidence.get("profiler_conflicts", []))


def test_harness_frame_lookup_is_cached():
    from harness.source_identity import is_harness_frame
    filename = str(Path(is_harness_frame.__code__.co_filename))
    assert is_harness_frame(filename) is True
    assert is_harness_frame(filename) is True
    assert is_harness_frame(str(Path(__file__))) is False


def test_test_runner_sets_hard_memory_limit_without_changing_controller(monkeypatch):
    from harness import project_test_runner as runner
    applied = []
    monkeypatch.setattr(runner.platform, "system", lambda: "Linux")
    monkeypatch.setattr(runner.resource, "getrlimit", lambda _: (runner.resource.RLIM_INFINITY,
                                                               runner.resource.RLIM_INFINITY))
    monkeypatch.setattr(runner.resource, "setrlimit", lambda kind, values: applied.append((kind, values)))
    assert runner._limit_test_memory({}) == 2 * 1024**3
    assert applied == [(runner.resource.RLIMIT_AS, (2 * 1024**3, 2 * 1024**3)),
                       (runner.resource.RLIMIT_CORE, (0, 0))]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux test process memory containment")
def test_runaway_test_allocation_fails_inside_a_child_process(tmp_path):
    code = ("from harness.project_test_runner import _limit_test_memory\n"
            "_limit_test_memory({'memory_limit_bytes':128*1024**2})\n"
            "try:\n"
            "    data=bytearray(256*1024**2)\n"
            "except MemoryError:\n"
            "    print('contained MemoryError')\n")
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert "contained MemoryError" in result.stdout


def test_quiet_hang_partial_progress_and_child_cleanup(tmp_path, monkeypatch):
    import harness.runtime as runtime
    monkeypatch.setattr(runtime, "PROGRESS_INTERVAL", 0.05)
    log = tmp_path / "quiet.log"
    quiet = runtime.execute([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path,
                            {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"},
                            timeout=0.4, log=log)
    assert quiet.timed_out
    timeout = json.loads(log.with_name("quiet.log.timeout.json").read_text())
    assert timeout["timed_out"] is True
    assert timeout["deadline_seconds"] == 0.4
    assert timeout["progress"] is None
    assert timeout["output_log"] == "quiet.log"
    assert "progress elapsed=" in log.read_text()

    partial_log = tmp_path / "partial.log"
    progress = partial_log.with_name("partial.log.progress.json")
    code = ("import json,sys,time\n"
            "open(sys.argv[1],'w').write(json.dumps({'test':'tests/test_demo.py::test_add','phase':'call'}))\n"
            "print('partial-output', flush=True)\n"
            "time.sleep(30)\n")
    partial = runtime.execute([sys.executable, "-c", code, str(progress)], tmp_path,
                              {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"},
                              timeout=0.4, log=partial_log)
    assert partial.timed_out
    saved = json.loads(partial_log.with_name("partial.log.timeout.json").read_text())
    assert saved["progress"]["phase"] == "call"
    assert saved["progress"]["test"].endswith("test_add")
    assert "partial-output" in partial_log.read_text()
    assert "test=tests/test_demo.py::test_add" in partial_log.read_text()

    child_log = tmp_path / "child.log"
    pidfile = tmp_path / "child.pid"
    child_code = ("import os,sys,time\n"
                  "child=os.fork()\n"
                  "if child==0:\n"
                  "    time.sleep(60)\n"
                  "    os._exit(0)\n"
                  "open(sys.argv[1],'w').write(str(child))\n"
                  "time.sleep(60)\n")
    cleaned = runtime.execute([sys.executable, "-c", child_code, str(pidfile)], tmp_path,
                              {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"},
                              timeout=0.4, log=child_log)
    assert cleaned.timed_out
    pid = int(pidfile.read_text())
    deadline = time.time() + 2
    gone = False
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            gone = True
            break
        time.sleep(0.05)
    assert gone


def test_verified_wheel_hash_survives_an_ignored_sdist_record(tmp_path):
    from harness import project_build
    payload = b"payload"
    info = "demo-1.0.0.dist-info"
    metadata = b"Metadata-Version: 2.1\nName: demo\nVersion: 1.0.0\n\n"
    wheel_body = {
        f"{info}/METADATA": metadata,
        f"{info}/WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    blob = tmp_path / "demo-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(blob, "w") as archive:
        for name, data in wheel_body.items():
            archive.writestr(name, data)
    digest = hashlib.sha256(blob.read_bytes()).hexdigest()
    pylock = tmp_path / "pylock.toml"
    pylock.write_text(
        'lock-version = "1.0"\n[[packages]]\nname = "demo"\nversion = "1.0.0"\n'
        'sdist = { url = "https://example.test/demo-1.0.0.tar.gz", hashes = { sha256 = "' + ("b" * 64) + '" } }\n'
        "wheels = [{ url = " + json.dumps(blob.as_uri()) + ", hashes = { sha256 = " + json.dumps(digest) + " } }]\n"
    )
    artifacts = project_build._materialize_pylock(pylock, tmp_path / "out")
    assert artifacts[0]["sha256"] == digest
    assert artifacts[0]["name"] == "demo"
