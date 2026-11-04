"""Trusted process primitives and local toolchain paths."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import signal
import selectors
import subprocess
import time

ROOT = Path(__file__).resolve().parents[1]


def clean_env(root: Path = ROOT) -> dict[str, str]:
    """Use an allowlist, not a secret-name denylist."""
    env = {name: os.environ[name] for name in ("LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT") if name in os.environ}
    env.update({
        "PATH": f"{ROOT / '.toolchain/cargo/bin'}:{ROOT / '.venv/bin'}:/usr/bin:/bin:/usr/sbin:/sbin",
        "CARGO_HOME": str(ROOT / ".toolchain/cargo"),
        "RUSTUP_HOME": str(ROOT / ".toolchain/rustup"),
        "VIRTUAL_ENV": str(ROOT / ".venv"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "CARGO_NET_OFFLINE": "true",
        "PYO3_PYTHON": str(ROOT / ".venv/bin/python"),
        "HOME": str(root / "runs/home"),
    })
    return env


@dataclass
class CommandResult:
    argv: list[str]
    returncode: int
    output: str
    seconds: float
    timed_out: bool = False


def execute(argv: list[str], cwd: Path, env: dict[str, str], timeout: float = 300,
            output_limit: int = 24000, log: Path | None = None) -> CommandResult:
    start = time.monotonic()
    # Bound both model-visible output and the complete artifact. Drain pipes
    # incrementally; a noisy process must not exhaust disk or controller RAM.
    target = None
    if log:
        log.parent.mkdir(parents=True, exist_ok=True)
        if log.parent.resolve() != log.parent.absolute() or log.is_symlink():
            raise PermissionError("log path contains a symlink")
        target = os.fdopen(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "wb")
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            start_new_session=True, stdin=subprocess.DEVNULL)
    data, total, timed_out, limited = bytearray(), 0, False, False
    selector = selectors.DefaultSelector()
    selector.register(proc.stdout, selectors.EVENT_READ)
    try:
        while selector.get_map():
            if time.monotonic() - start >= timeout:
                timed_out = True
                break
            for key, _ in selector.select(timeout=min(0.1, timeout)):
                chunk = key.fileobj.read1(65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                total += len(chunk)
                data.extend(chunk[:max(0, output_limit - len(data))])
                if target:
                    target.write(chunk[:max(0, 8_000_000 - (total - len(chunk)))])
                if total > 8_000_000:
                    limited = True
                    break
            if limited:
                break
    finally:
        # Once stdout reaches EOF, the direct child has normally exited. Avoid
        # signaling a reaped PID: macOS sandbox policy can reject that syscall.
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                proc.kill()
        proc.wait()
        proc.stdout.close()
        selector.close()
        if target:
            target.close()
    text = data.decode("utf-8", errors="replace")
    if total > output_limit:
        text += "\n[output truncated; see command artifact]"
    if limited:
        text += "\n[command killed: output exceeded 8 MB]"
    return CommandResult(argv, proc.returncode, text, time.monotonic() - start, timed_out)


def dump(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def assert_upstream(root: Path = ROOT) -> None:
    manifest = json.loads((root / "docs/upstream-lock.json").read_text())
    for name, expected in manifest["files"].items():
        path = root / "upstream" / name
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError(f"upstream changed: {name}")
        if name.startswith("netaddr/tests/") or name.startswith("docs/") or name == "pytest.ini":
            working = root / "work" / name
            if not working.is_file() or hashlib.sha256(working.read_bytes()).hexdigest() != expected:
                raise ValueError(f"upstream test or documentation copy changed: {name}")
    for path in (root / "upstream").rglob("*"):
        if path.is_file() and "__pycache__" not in path.parts and str(path.relative_to(root / "upstream")) not in manifest["files"]:
            raise ValueError(f"unexpected upstream file: {path}")


def baseline(root: Path = ROOT) -> dict:
    assert_upstream(root)
    artifacts = root / "runs/baseline"
    artifacts.mkdir(parents=True, exist_ok=True)
    python = str(ROOT / ".venv/bin/python")
    env = clean_env(root)
    env["PYTHONPATH"] = str(root / "work")
    provenance = execute([python, "-c", "import netaddr,pathlib; print(netaddr.__file__); assert pathlib.Path(netaddr.__file__).resolve().is_relative_to(pathlib.Path.cwd())"], root / "work", env)
    if provenance.returncode:
        raise RuntimeError(provenance.output)
    argv = [python, "-m", "pytest", "-p", "pytest_cov", "--import-mode=importlib", "-c", "pytest.ini", ".",
            "--ignore=netaddr/_orig", "--cov=netaddr", "--cov-branch", "--cov-context=test",
            f"--cov-report=json:{artifacts / 'coverage.json'}", f"--junitxml={artifacts / 'junit.xml'}"]
    result = execute(argv, root / "work", env, timeout=300, log=artifacts / "pytest.log")
    report = {"command": asdict(result), "import_provenance": provenance.output,
              "python": execute([python, "--version"], root, env).output}
    dump(artifacts / "result.json", report)
    assert_upstream(root)
    return report
