"""Two independent Python processes prevent reference/candidate contamination."""
from __future__ import annotations
import json
import os
from pathlib import Path
import select
import signal
import subprocess
from .runtime import ROOT, clean_env


class Oracle:
    def __init__(self, package_root: Path, prefix=None, timeout=10):
        self.timeout = timeout
        argv = [str(ROOT / ".venv/bin/python"), "-I", "-B", str(ROOT / "harness/oracle.py"), "--package-root", str(package_root)]
        self.proc = subprocess.Popen([*(prefix or []), *argv], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, env=clean_env(), start_new_session=True, text=True)

    def call(self, module, function, args=(), kwargs=None):
        self.proc.stdin.write(json.dumps({"module": module, "function": function, "args": args, "kwargs": kwargs or {}}) + "\n")
        self.proc.stdin.flush()
        ready, _, _ = select.select([self.proc.stdout], [], [], self.timeout)
        if not ready:
            raise TimeoutError("oracle timed out")
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("oracle exited without a result")
        result = json.loads(line)
        if "protocol_error" in result:
            raise RuntimeError(result["protocol_error"])
        return result

    def close(self):
        if self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGKILL)
        self.proc.wait()
        self.proc.stdin.close()
        self.proc.stdout.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def assert_parity(reference, candidate, module, function, args=(), kwargs=None):
    expected = reference.call(module, function, args, kwargs)
    actual = candidate.call(module, function, args, kwargs)
    assert not expected["provenance"]["native_loaded"], "reference imported the native candidate"
    assert actual["outcome"] == expected["outcome"], {"module": module, "function": function,
        "args": args, "kwargs": kwargs, "reference": expected, "candidate": actual}
    return actual
