#!/usr/bin/python3
"""Root-owned sudo target: stage credentials and run one controller unit."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time


ID = re.compile(r"^[a-f0-9]{12}$")
OFFSET = re.compile(r"^[0-9]{1,12}$")
CREDENTIAL_ROOT = Path("/run/portlab")
JOB_ROOT = Path("/var/lib/portlab/jobs")
LOCK_ROOT = Path("/run/lock")
INSTALL_ROOT = Path("/opt/portlab")


def _database_url_is_valid(value):
    # This launcher validates credentials before installing current harness
    # source. A baked image may not contain harness.database_url yet.
    if isinstance(value, str):
        try:
            value = value.encode("ascii")
        except UnicodeEncodeError:
            return False
    if not isinstance(value, bytes):
        return False
    if not value or len(value) > 16_000 or any(byte <= 32 or byte > 126 for byte in value):
        return False
    return any(value.startswith(prefix) and len(value) > len(prefix)
               for prefix in (b"postgresql://", b"postgres://"))


@contextmanager
def _remote_start_lock(job_id):
    LOCK_ROOT.mkdir(mode=0o755, parents=True, exist_ok=True)
    path = LOCK_ROOT / ("portlab-controller-" + job_id + ".lock")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _unit_state(unit):
    result = subprocess.run(["/usr/bin/systemctl", "is-active", unit],
                            capture_output=True, text=True, timeout=5)
    return result.stdout.strip()


def _activity_line(job_id, message):
    path = JOB_ROOT / job_id / "activity.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    line = (stamp + " # " + message + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def _read_line(limit=16_384):
    value = sys.stdin.buffer.readline(limit)
    if b"\n" in value[:-1]:
        raise SystemExit("controller credentials must be single lines")
    return value.strip()


def _stage_secret(directory, name, value):
    path = directory / name
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as output:
        output.write(value + b"\n")
    return path


def _start(job_id):
    unit = "portlab-controller-" + job_id
    # A reconnect can retry after SSH lost the response. Keep the running unit.
    if _unit_state(unit) in {"active", "activating"}:
        print(unit)
        return 0
    deepseek = _read_line()
    token = _read_line()
    database = _read_line()
    if not deepseek.startswith(b"sk-") or len(deepseek) > 16_000:
        raise SystemExit("a valid DeepSeek API key is required")
    if (len(token) < 8 or len(token) > 16_000 or token.startswith(b"sk-") or
            any(byte <= 32 or byte > 126 for byte in token)):
        raise SystemExit("a valid DigitalOcean token is required")
    if database and not _database_url_is_valid(database):
        raise SystemExit("a valid database URL is required")
    directory = CREDENTIAL_ROOT
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chown(directory, 0, 0)
    directory.chmod(0o700)
    deepseek_path = _stage_secret(directory, job_id + ".deepseek", deepseek)
    token_path = _stage_secret(directory, job_id + ".digitalocean", token)
    database_path = _stage_secret(directory, job_id + ".database", database) if database else None
    ready = JOB_ROOT / job_id / "credential-ready"
    ready.parent.mkdir(parents=True, exist_ok=True)
    ready.unlink(missing_ok=True)
    # The portlab child starts the worker through sudo. no_new_privs would block that.
    command = ["/usr/bin/systemd-run", "--quiet", "--collect", "--unit=" + unit,
               "--property=UMask=0077",
               "--property=LoadCredential=deepseek:" + str(deepseek_path),
               "--property=LoadCredential=digitalocean:" + str(token_path)]
    if database_path is not None:
        command.append("--property=LoadCredential=database:" + str(database_path))
    command.extend(["/usr/local/sbin/portlab-controller", "run", job_id])
    started = False
    try:
        subprocess.run(command, check=True, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            state = _unit_state(unit)
            if state == "active":
                started = True
                break
            if state in {"failed", "inactive"}:
                break
            time.sleep(0.25)
        if not started:
            raise SystemExit("systemd did not start the PortLab controller")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not ready.is_file():
            time.sleep(0.05)
        if not ready.is_file():
            raise SystemExit("PortLab controller did not receive its credentials")
        deepseek_path.unlink(missing_ok=True)
        token_path.unlink(missing_ok=True)
        if database_path is not None:
            database_path.unlink(missing_ok=True)
        ready.unlink(missing_ok=True)
    except subprocess.CalledProcessError:
        raise SystemExit("systemd could not start the PortLab controller") from None
    print(unit)
    return 0


def _confirm_credentials(job_id):
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if not directory:
        raise SystemExit("systemd did not provide controller credentials")
    root = Path(directory)
    deepseek = root / "deepseek"
    token = root / "digitalocean"
    for path in (deepseek, token):
        if path.is_symlink() or not path.is_file():
            raise SystemExit("systemd controller credential is missing")
    if not deepseek.read_bytes().strip().startswith(b"sk-"):
        raise SystemExit("systemd provided an invalid DeepSeek credential")
    token_bytes = token.read_bytes().strip()
    if len(token_bytes) < 8 or any(byte <= 32 or byte > 126 for byte in token_bytes):
        raise SystemExit("systemd provided an invalid DigitalOcean credential")
    database = root / "database"
    if database.is_symlink() or database.exists():
        if (database.is_symlink() or not database.is_file() or
                not _database_url_is_valid(database.read_bytes().strip())):
            raise SystemExit("systemd provided an invalid database credential")
    ready = JOB_ROOT / job_id / "credential-ready"
    ready.parent.mkdir(parents=True, exist_ok=True)
    ready.touch(mode=0o600, exist_ok=True)
    ready.chmod(0o600)


def _runtime_ready():
    return ((INSTALL_ROOT / ".venv/bin/python").is_file() and
            (INSTALL_ROOT / ".toolchain/portlab-ready.json").is_file())


def install_plan(runtime_ready):
    """Always replace harness source. A baked image is checked, not reinstalled."""
    return {"source": True, "check": bool(runtime_ready), "bootstrap": not runtime_ready,
            "chown_opt": False}


def _install_runtime(job_id):
    plan = install_plan(_runtime_ready())
    manifest_path = JOB_ROOT / job_id / "source-manifest.json"
    manifest = json.loads(manifest_path.read_text())
    digest = manifest.get("bundle_sha256")
    if not isinstance(digest, str) or len(digest) != 64:
        raise SystemExit("source manifest is missing its bundle digest")
    _activity_line(job_id, "installing source")
    subprocess.run(["/usr/local/sbin/portlab-cloud-init", "install", job_id, digest],
                   check=True, timeout=1800)
    if plan["check"]:
        _activity_line(job_id, "checking baked runtime")
        subprocess.run(["/usr/bin/python3.12", "/opt/portlab/scripts/bootstrap_linux.py",
                        "--root", "/opt/portlab", "--check"], check=True, timeout=120)
    if plan["bootstrap"]:
        _activity_line(job_id, "bootstrapping runtime")
        subprocess.run(["/usr/bin/python3.12", "/opt/portlab/scripts/bootstrap_linux.py",
                        "--root", "/opt/portlab"], check=True, timeout=3600)
    subprocess.run(["/usr/bin/chown", "-R", "portlab:portlab", str(JOB_ROOT / job_id)],
                   check=True, timeout=60)
    _activity_line(job_id, "runtime ready")


def _readable_credentials(job_id, source):
    """Copy systemd's read-only credentials into a directory the portlab user can read."""
    parent = Path("/run/portlab-private")
    parent.mkdir(mode=0o711, parents=True, exist_ok=True)
    parent.chmod(0o711)
    destination = parent / (job_id + "-credentials")
    destination.mkdir(mode=0o700, exist_ok=True)
    for path in Path(source).iterdir():
        if path.is_symlink() or not path.is_file():
            continue
        target = destination / path.name
        target.write_bytes(path.read_bytes())
        target.chmod(0o400)
    subprocess.run(["/usr/bin/chown", "-R", "portlab:portlab", str(destination)],
                   check=True, timeout=30)
    destination.chmod(0o500)
    return str(destination)


def _run(job_id):
    _confirm_credentials(job_id)
    _install_runtime(job_id)
    credential_dir = _readable_credentials(job_id, os.environ["CREDENTIALS_DIRECTORY"])
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": "/home/portlab",
           "LANG": "C.UTF-8", "PYTHONPATH": "/opt/portlab",
           "CREDENTIALS_DIRECTORY": credential_dir}
    try:
        result = subprocess.run(
            ["/usr/sbin/runuser", "-u", "portlab", "--",
             "/opt/portlab/.venv/bin/python", "-m", "harness.portlab_remote",
             "supervise", job_id],
            env=env, check=False, timeout=7 * 24 * 3600)
        return result.returncode
    finally:
        worker_credentials = Path("/run/portlab-private") / (job_id + "-worker-credentials")
        if worker_credentials.is_symlink():
            worker_credentials.unlink(missing_ok=True)
        elif worker_credentials.is_dir():
            worker_credentials.chmod(0o700)
            shutil.rmtree(worker_credentials)


def _activity(job_id, offset):
    if not OFFSET.fullmatch(offset):
        raise SystemExit("invalid activity offset")
    start = int(offset)
    path = JOB_ROOT / job_id / "activity.log"
    if path.is_symlink() or not path.is_file():
        return 0
    data = path.read_bytes()
    if start > len(data):
        start = 0
    sys.stdout.buffer.write(data[start:])
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start")
    start.add_argument("job_id")
    run = commands.add_parser("run")
    run.add_argument("job_id")
    activity = commands.add_parser("activity")
    activity.add_argument("job_id")
    activity.add_argument("offset", nargs="?", default="0")
    args = parser.parse_args(argv)
    if not ID.fullmatch(args.job_id):
        raise SystemExit("invalid job ID")
    if args.command == "activity":
        return _activity(args.job_id, args.offset)
    if args.command == "run":
        return _run(args.job_id)
    with _remote_start_lock(args.job_id):
        return _start(args.job_id)


if __name__ == "__main__":
    raise SystemExit(main())
