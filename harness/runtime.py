"""Trusted process primitives and local toolchain paths."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shlex
import signal
import selectors
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
_SECRET_BYTES = re.compile(br"sk-[A-Za-z0-9_\-]{8,4000}|[Bb]earer\s+\S{8,4000}")
_SECRET_ENV = ("DEEPSEEK_API_KEY", "DIGITALOCEAN_TOKEN", "DIGITAL_OCEAN_TOKEN", "DATABASE_URL")


def redact_bytes(data: bytes) -> bytes:
    """Remove controller credentials before text is written to a local log."""
    for name in _SECRET_ENV:
        secret = os.environ.get(name)
        if secret and len(secret) >= 8:
            data = data.replace(secret.encode(), b"[REDACTED]")
    return _SECRET_BYTES.sub(b"[REDACTED]", data)


def _open_secret_suffix(data: bytes) -> int:
    """Bytes at the end that may be a credential split across reads."""
    window = data[-4096:]
    for marker in (b"sk-", b"Bearer ", b"bearer "):
        index = window.rfind(marker)
        if index == -1:
            continue
        tail = window[index:]
        if marker == b"sk-":
            if re.search(br"[^A-Za-z0-9_\-]", tail[3:]):
                continue
        elif re.search(br"\s", tail[len(marker):]):
            continue
        if len(tail) <= 4000:
            return len(tail)
    for name in _SECRET_ENV:
        secret = os.environ.get(name)
        if not secret or len(secret) < 8:
            continue
        raw = secret.encode()
        limit = min(len(raw) - 1, len(data))
        for size in range(limit, 0, -1):
            if data.endswith(raw[:size]):
                return size
    for prefix in (b"sk-", b"sk", b"Bearer", b"bearer"):
        if data.endswith(prefix):
            return len(prefix)
    return 0


class StreamingRedactor:
    """Redact credentials even when a token arrives across chunk boundaries."""

    def __init__(self, emit):
        self._emit = emit
        self._hold = b""

    def write(self, chunk: bytes):
        if not chunk:
            return
        data = self._hold + chunk
        pending = _open_secret_suffix(data)
        emit, self._hold = data[:-pending] if pending else data, data[-pending:] if pending else b""
        if emit:
            self._emit(redact_bytes(emit))

    def flush(self):
        if self._hold:
            self._emit(redact_bytes(self._hold))
            self._hold = b""


def _mirror_stderr(data: bytes):
    try:
        sys.stderr.buffer.write(data)
        sys.stderr.buffer.flush()
    except (OSError, ValueError):
        return


def _append_activity_log(path, data: bytes):
    """Append redacted command output where the controller can read it."""
    target = Path(path)
    if target.name != "activity.log" or not data:
        return
    try:
        if target.is_symlink() or (target.parent.exists() and target.parent.is_symlink()):
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    except OSError:
        return
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                break
            view = view[written:]
    finally:
        os.close(fd)


def _activity_emitters():
    targets = []
    if os.environ.get("PORTLAB_VM_LOG") == "1":
        targets.append(_mirror_stderr)
    path = os.environ.get("PORTLAB_ACTIVITY_LOG")
    if path:
        targets.append(lambda data, activity=path: _append_activity_log(activity, data))
    return targets


def load_local_env(root: Path = ROOT) -> None:
    """Load controller credentials from .env without overriding the process environment."""
    path = Path(root) / ".env"
    if path.is_symlink() or not path.is_file():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key.removeprefix("export ").strip()
        if not key or key in os.environ:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ[key] = value
    token = os.environ.get("DIGITAL_OCEAN_TOKEN")
    if token and not os.environ.get("DIGITALOCEAN_TOKEN"):
        os.environ["DIGITALOCEAN_TOKEN"] = token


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


PROGRESS_INTERVAL = 15


@dataclass
class CommandResult:
    argv: list[str]
    returncode: int
    output: str
    seconds: float
    timed_out: bool = False


def _read_progress(path: Path | None):
    if path is None or not path.is_file():
        return None
    try:
        value = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(value, dict):
        return None
    return {"test": str(value.get("test") or "")[:200], "phase": str(value.get("phase") or "")[:40]}


def _emit_progress(elapsed, progress, target, targets):
    test = (progress or {}).get("test") or ""
    phase = (progress or {}).get("phase") or ""
    line = f"progress elapsed={elapsed:.0f}s"
    if test:
        line += f" test={test} phase={phase}"
    payload = redact_bytes((line + "\n").encode())
    if target:
        target.write(payload)
        target.flush()
    for emit in targets or ():
        emit(payload)


def execute(argv: list[str], cwd: Path, env: dict[str, str], timeout: float = 300,
            output_limit: int = 24000, log: Path | None = None) -> CommandResult:
    start = time.monotonic()
    # Bound both model-visible output and the complete artifact. Drain pipes
    # incrementally; a noisy process must not exhaust disk or controller RAM.
    target = None
    progress_path = None
    if log:
        log.parent.mkdir(parents=True, exist_ok=True)
        if log.parent.resolve() != log.parent.absolute() or log.is_symlink():
            raise PermissionError("log path contains a symlink")
        target = os.fdopen(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "wb")
        progress_path = log.with_name(log.name + ".progress.json")
    # The remote worker sets these so command output reaches the live local log
    # while the command is still running. The activity file is what the
    # controller can read; stderr covers the foreground SSH session.
    mirror = None
    targets = _activity_emitters()
    if targets:
        header = redact_bytes(b"\n$ " + shlex.join(argv).encode(errors="replace") + b"\n")
        for emit in targets:
            emit(header)
        mirror = StreamingRedactor(lambda data: [emit(data) for emit in targets])
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            start_new_session=True, stdin=subprocess.DEVNULL)
    head, tail, total, timed_out, limited = bytearray(), bytearray(), 0, False, False
    last_progress = start
    selector = selectors.DefaultSelector()
    selector.register(proc.stdout, selectors.EVENT_READ)
    try:
        while selector.get_map():
            now = time.monotonic()
            if now - start >= timeout:
                timed_out = True
                break
            if now - last_progress >= PROGRESS_INTERVAL:
                _emit_progress(now - start, _read_progress(progress_path), target, targets)
                last_progress = now
            for key, _ in selector.select(timeout=min(0.1, max(0.0, timeout - (time.monotonic() - start)))):
                chunk = key.fileobj.read1(65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                total += len(chunk)
                head_limit = max(1, output_limit // 2)
                tail_limit = max(1, output_limit - head_limit)
                head_remaining = max(0, head_limit - len(head))
                if head_remaining:
                    head.extend(chunk[:head_remaining])
                overflow = chunk[head_remaining:] if head_remaining else chunk
                if len(overflow) >= tail_limit:
                    tail[:] = overflow[-tail_limit:]
                else:
                    tail.extend(overflow)
                    if len(tail) > tail_limit:
                        del tail[:-tail_limit]
                visible = chunk[:max(0, 8_000_000 - (total - len(chunk)))]
                if target and visible:
                    target.write(visible)
                if mirror and visible:
                    mirror.write(visible)
                if total > 8_000_000:
                    limited = True
                    break
            if limited:
                break
    finally:
        if timed_out and log is not None:
            if target:
                target.flush()
            dump(log.with_name(log.name + ".timeout.json"), {
                "timed_out": True, "deadline_seconds": timeout,
                "elapsed_seconds": time.monotonic() - start,
                "progress": _read_progress(progress_path), "output_log": log.name})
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
        if mirror:
            mirror.flush()
        if target:
            target.close()
    data = bytes(head + (b"\n[... output truncated ...]\n" if total > output_limit else b"") + tail)
    text = data.decode("utf-8", errors="replace")
    if total > output_limit:
        text += "\n[output truncated; see command artifact]"
    if limited:
        text += "\n[command killed: output exceeded 8 MB]"
    return CommandResult(argv, proc.returncode, text, time.monotonic() - start, timed_out)


def dump(path: Path, value) -> None:
    """Write JSON via a private temporary file so a concurrent reader never sees a prefix."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, indent=2, sort_keys=True) + "\n"
    temp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(8).hex()}.tmp")
    try:
        temp.write_text(payload)
        os.replace(temp, path)
    except Exception:
        temp.unlink(missing_ok=True)
        raise
