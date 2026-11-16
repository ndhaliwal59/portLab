#!/usr/bin/python3
"""Root-owned sudo target: stage credentials and start one fixed worker unit."""
import argparse
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import re
import subprocess
import sys
import time


ID = re.compile(r"^[a-f0-9]{12}$")
RUN = re.compile(r"^[a-f0-9]{12}$")
CREDENTIAL_ROOT = Path("/run/portlab")
JOB_ROOT = Path("/var/lib/portlab/jobs")
LOCK_ROOT = Path("/run/lock")
PRIVATE_ROOT = Path("/run/portlab-private")


@contextmanager
def _remote_start_lock(job_id):
    LOCK_ROOT.mkdir(mode=0o755, parents=True, exist_ok=True)
    path = LOCK_ROOT / ("portlab-start-" + job_id + ".lock")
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


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("job_id")
    parser.add_argument("run_id")
    parser.add_argument("mode", choices=["live", "offline"])
    args = parser.parse_args(argv)
    if not ID.fullmatch(args.job_id) or not RUN.fullmatch(args.run_id):
        raise SystemExit("invalid job or run ID")
    with _remote_start_lock(args.job_id):
        return _start_worker(args)


def _start_worker(args):
    unit = "portlab-job-" + args.job_id
    # A reconnect can retry after the SSH client lost its response even though
    # systemd accepted the first launch. Return the existing unit instead of
    # attempting a second launch or restaging the credential.
    if _unit_state(unit) in {"active", "activating"}:
        print(unit)
        return 0
    command = ["/usr/bin/systemd-run", "--quiet", "--collect", "--unit=" + unit,
        "--property=User=portlab", "--property=WorkingDirectory=/opt/portlab",
        "--property=UMask=0077", "--property=NoNewPrivileges=yes",
        "--property=PrivateTmp=yes", "--property=ProtectSystem=strict",
        "--property=ReadWritePaths=/opt/portlab/runs /var/lib/portlab/jobs /tmp",
        "/opt/portlab/.venv/bin/python", "-m", "harness.portlab_remote",
        "execute", args.job_id, args.run_id, args.mode]
    credential = None
    credential_ready = None
    if args.mode == "live":
        value = sys.stdin.buffer.readline(16_384).strip()
        if not value.startswith(b"sk-") or len(value) > 16_000 or b"\n" in value:
            raise SystemExit("a valid DeepSeek API key is required")
        directory = CREDENTIAL_ROOT
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chown(directory, 0, 0); directory.chmod(0o700)
        credential = directory / (args.job_id + ".deepseek")
        credential_ready = JOB_ROOT / args.job_id / "credential-ready"
        credential_ready.unlink(missing_ok=True)
        # This path is root-owned inside a mode-0700 directory. A prior
        # invocation may have exited before its finally block removed it.
        # The unit was confirmed inactive above, so discard that stale staged
        # copy before creating a fresh O_EXCL file.
        credential.unlink(missing_ok=True)
        fd = os.open(credential, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as output:
            output.write(value + b"\n")
        # The workflow can launch more than one worker process. Keep its
        # private credential outside the packaged job tree until the
        # controller supervisor has finished the whole run.
        private_root = PRIVATE_ROOT
        if private_root.is_symlink():
            raise SystemExit("private credential root is unsafe")
        private_root.mkdir(mode=0o711, parents=True, exist_ok=True)
        private_root.chmod(0o711)
        readable = private_root / (args.job_id + "-worker-credentials")
        if readable.is_symlink():
            raise SystemExit("worker credential directory is unsafe")
        readable.mkdir(mode=0o700, exist_ok=True)
        secret = readable / "deepseek"
        secret.unlink(missing_ok=True)
        fd = os.open(secret, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
        with os.fdopen(fd, "wb") as output:
            output.write(value + b"\n")
        try:
            import pwd
            account = pwd.getpwnam("portlab")
            uid, gid = account.pw_uid, account.pw_gid
        except KeyError:
            uid, gid = 0, 0
        os.chown(readable, uid, gid)
        os.chown(secret, uid, gid)
        readable.chmod(0o700)
        command.insert(5, "--property=Environment=CREDENTIALS_DIRECTORY=" + str(readable))
    started = False
    try:
        subprocess.run(command, check=True, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            state = subprocess.run(["/usr/bin/systemctl", "is-active", unit],
                                   capture_output=True, text=True, timeout=5)
            if state.stdout.strip() == "active":
                started = True
                break
            if state.stdout.strip() in {"failed", "inactive"}:
                break
            time.sleep(0.25)
        if not started:
            raise SystemExit("systemd did not start the PortLab worker")
        if credential_ready:
            # systemd-run returns as soon as the unit is queued. Keep the
            # root-only source file until the service has read systemd's copy;
            # unlinking it earlier races systemd's asynchronous credential setup.
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline and not credential_ready.is_file():
                time.sleep(0.05)
            if not credential_ready.is_file():
                journal = subprocess.run(["/usr/bin/journalctl", "-u", unit, "--no-pager", "-n", "30"],
                                         capture_output=True, text=True, timeout=15)
                raise SystemExit("PortLab worker did not receive its approved credential\n" + (journal.stdout or journal.stderr or "")[-1200:])
            credential.unlink(missing_ok=True)
            credential_ready.unlink(missing_ok=True)
    except subprocess.CalledProcessError:
        raise SystemExit("systemd could not start the PortLab worker") from None
    print(unit)
    return 0


if __name__ == "__main__":
    main()
