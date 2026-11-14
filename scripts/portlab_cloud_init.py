#!/usr/bin/python3
"""Minimal cloud-init helper; verifies and safely installs the source bundle."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import pwd
import shutil
import tarfile
import tempfile


CONTROLLED_ROOTS = ("harness", "scripts", "tests", "docs")
CONTROLLED_FILES = ("pyproject.toml", "requirements.in", "requirements.lock", "rust-toolchain.toml",
                    "AGENTS.md", ".python-version")
SCRUB_FILES = (
    "/var/lib/portlab/bootstrap-ready",
    "/home/portlab/.ssh/authorized_keys",
    "/root/.ssh/authorized_keys",
    "/etc/ssh/ssh_host_ed25519_key", "/etc/ssh/ssh_host_ed25519_key.pub",
    "/etc/ssh/ssh_host_rsa_key", "/etc/ssh/ssh_host_rsa_key.pub",
    "/etc/ssh/ssh_host_ecdsa_key", "/etc/ssh/ssh_host_ecdsa_key.pub",
    "/opt/portlab/.env",
    "/root/.bash_history", "/home/portlab/.bash_history",
    "/root/.ssh/known_hosts", "/home/portlab/.ssh/known_hosts",
)
SCRUB_TREES = (
    "/var/lib/portlab/jobs",
    "/var/lib/cloud",
    "/var/log/journal",
    "/run/portlab",
    "/tmp/portlab",
)


def runtime_ownership_is_full(destination):
    """A bake-time chown is recorded in the toolchain stamp. Do not walk those trees again."""
    stamp = destination / ".toolchain" / "portlab-ready.json"
    if not stamp.is_file():
        return False
    try:
        data = json.loads(stamp.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    return data.get("ownership") == "full"


def preserved_runtime_prefixes(destination):
    if not runtime_ownership_is_full(destination):
        return []
    return [destination / ".venv", destination / ".toolchain"]


def _under_preserved(path, prefixes):
    return any(path == prefix or prefix in path.parents for prefix in prefixes)


def install_chown_roots(destination):
    """Directories the installer may walk. A full ownership stamp leaves .venv and .toolchain alone."""
    preserved = set(preserved_runtime_prefixes(destination))
    return [path for path in destination.iterdir() if path not in preserved]


def set_runtime_ownership(destination, uid, gid):
    for name in (".venv", ".toolchain", "runs"):
        path = destination / name
        path.mkdir(parents=True, exist_ok=True)
        for child in path.rglob("*"):
            os.chown(child, uid, gid, follow_symlinks=False)
        os.chown(path, uid, gid)
        path.chmod(0o700)


def remove_stale_source(destination, expected_files):
    """Drop harness files the new bundle no longer contains. Runtime trees stay."""
    expected = set(expected_files)
    for name in CONTROLLED_FILES:
        path = destination / name
        if path.is_file() and not path.is_symlink() and name not in expected:
            path.unlink()
    for controlled in CONTROLLED_ROOTS:
        base = destination / controlled
        if not base.is_dir():
            continue
        files = [path for path in base.rglob("*") if path.is_file() and not path.is_symlink()]
        for path in files:
            relative = path.relative_to(destination).as_posix()
            if relative not in expected:
                path.unlink()
        directories = [path for path in base.rglob("*") if path.is_dir() and not path.is_symlink()]
        for path in sorted(directories, key=lambda item: len(item.parts), reverse=True):
            try:
                path.rmdir()
            except OSError:
                pass


def scrub():
    """Root-only image cleanup. The command list is fixed; callers cannot pass paths."""
    subprocess = __import__("subprocess")
    subprocess.run(["/usr/bin/cloud-init", "clean", "--logs", "--machine-id"], check=False)
    for path in SCRUB_FILES:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
    for tree in SCRUB_TREES:
        shutil.rmtree(tree, ignore_errors=True)
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        target = Path(path)
        if target.exists() or target.parent.is_dir():
            target.write_text("")
    print(json.dumps({"scrubbed": True}))


def bootstrap_toolchain():
    import subprocess
    subprocess.run(["/usr/bin/python3.12", "/opt/portlab/scripts/bootstrap_linux.py",
                    "--root", "/opt/portlab"], check=True)


def verify_image():
    """Confirm a fresh snapshot boots with the baked toolchain and no package install."""
    import subprocess
    userdata = Path("/var/lib/cloud/instance/user-data.txt")
    if userdata.is_file():
        preamble = "\n" + userdata.read_text().split("write_files:", 1)[0]
        package_key = "package_" + "update:"
        if "\npackages:" in preamble or ("\n" + package_key) in preamble:
            raise SystemExit("verification boot includes package installation")
    subprocess.run(["/opt/portlab/.venv/bin/python", "-c",
                    "import sys; assert sys.version.startswith('3.12.6')"], check=True)
    subprocess.run(["/opt/portlab/.toolchain/uv/uv", "--version"], check=True)
    rust_env = {"PATH": "/opt/portlab/.toolchain/cargo/bin:/usr/local/bin:/usr/bin:/bin",
                "HOME": "/opt/portlab/.toolchain/home",
                "CARGO_HOME": "/opt/portlab/.toolchain/cargo",
                "RUSTUP_HOME": "/opt/portlab/.toolchain/rustup-" + os.uname().sysname.lower() + "-" + os.uname().machine}
    subprocess.run(["/opt/portlab/.toolchain/cargo/bin/rustc", "--version"], check=True, env=rust_env)
    subprocess.run(["/opt/portlab/.toolchain/cargo/bin/cargo", "--version"], check=True, env=rust_env)
    subprocess.run(["/opt/portlab/.toolchain/py-spy/py-spy", "--version"], check=True)
    subprocess.run(["/usr/bin/python3.12", "/opt/portlab/scripts/bootstrap_linux.py",
                    "--root", "/opt/portlab", "--check"], check=True)
    account = pwd.getpwnam("portlab")
    runs = Path("/opt/portlab/runs")
    runs.mkdir(parents=True, exist_ok=True)
    os.chown(runs, account.pw_uid, account.pw_gid)
    runs.chmod(0o700)

    def _drop_to_portlab():
        os.setgid(account.pw_gid)
        os.setuid(account.pw_uid)

    subprocess.run(["/opt/portlab/.venv/bin/python", "-c",
                    "from pathlib import Path\n"
                    "from harness.sandbox import sandbox_for\n"
                    "root = Path('/opt/portlab')\n"
                    "sandbox_for(root, [root / 'harness'], [], root / 'runs/verify-sandbox').preflight()\n"],
                   check=True, cwd="/opt/portlab", preexec_fn=_drop_to_portlab,
                   env={"PATH": "/opt/portlab/.venv/bin:/usr/local/bin:/usr/bin:/bin",
                        "HOME": "/home/portlab", "PYTHONDONTWRITEBYTECODE": "1"})
    host_keys = [Path(path) for path in (
        "/etc/ssh/ssh_host_ed25519_key.pub", "/etc/ssh/ssh_host_ecdsa_key.pub",
        "/etc/ssh/ssh_host_rsa_key.pub")]
    if not any(path.is_file() and not path.is_symlink() and path.stat().st_size >= 32 for path in host_keys):
        raise SystemExit("verification droplet has no fresh SSH host key")
    py_spy = Path("/opt/portlab/.toolchain/py-spy/py-spy")
    print(json.dumps({"verified": True, "py_spy": {
        "version": subprocess.check_output([str(py_spy), "--version"], text=True).strip(),
        "binary_sha256": hashlib.sha256(py_spy.read_bytes()).hexdigest()}}))


def install(job_id, expected_sha, *, jobs_root=None, destination=None):
    if len(job_id) != 12 or any(char not in "0123456789abcdef" for char in job_id):
        raise SystemExit("invalid job ID")
    if len(expected_sha) != 64 or any(char not in "0123456789abcdef" for char in expected_sha):
        raise SystemExit("invalid bundle digest")
    jobs = Path(jobs_root) if jobs_root is not None else Path("/var/lib/portlab/jobs")
    source = jobs / job_id / "source.tar.gz"
    manifest_path = source.with_name("source-manifest.json")
    manifest = json.loads(manifest_path.read_text())
    expected_files = manifest.get("files")
    if not isinstance(expected_files, dict) or not expected_files:
        raise SystemExit("source manifest is invalid")
    actual = hashlib.sha256(source.read_bytes()).hexdigest()
    if actual != expected_sha:
        raise SystemExit("source bundle digest mismatch")
    destination = Path(destination) if destination is not None else Path("/opt/portlab")
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="portlab-bundle-") as staging:
        stage = Path(staging)
        with tarfile.open(source, "r:gz") as archive:
            members = archive.getmembers()
            seen = set()
            observed = {}
            for member in members:
                path = PurePosixPath(member.name)
                if (path.is_absolute() or ".." in path.parts or not path.parts or
                        not member.isfile() or member.issym() or member.islnk() or member.isdev()):
                    raise SystemExit("source bundle has an unsafe entry")
                if member.size > 64 * 1024 * 1024 or member.name in seen:
                    raise SystemExit("source bundle entry is oversized or duplicated")
                if path.parts[0] != "portlab":
                    raise SystemExit("source bundle entry is outside the harness root")
                seen.add(member.name)
                relative = PurePosixPath(*path.parts[1:]).as_posix()
                stream = archive.extractfile(member)
                if stream is None:
                    raise SystemExit("source bundle entry could not be read")
                observed[relative] = hashlib.sha256(stream.read()).hexdigest()
            if observed != expected_files:
                raise SystemExit("source files do not match their manifest")
            archive.extractall(stage, members=members, filter="data")
        extracted = stage / "portlab"
        if not (extracted / "harness/cli.py").is_file():
            raise SystemExit("source bundle is missing harness/cli.py")
        for path in extracted.rglob("*"):
            if path.is_symlink():
                raise SystemExit("source bundle contains a symlink")
        for path in sorted(extracted.rglob("*"), key=lambda item: len(item.parts)):
            relative = path.relative_to(extracted)
            target = destination / relative
            if path.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
                target.chmod(0o644)
        remove_stale_source(destination, expected_files)
    if os.geteuid() != 0:
        print(json.dumps({"installed": True, "bundle_sha256": actual}))
        return
    os.chown(destination, 0, 0)
    preserved = preserved_runtime_prefixes(destination)
    for root_path in install_chown_roots(destination):
        nodes = [root_path, *root_path.rglob("*")] if root_path.is_dir() else [root_path]
        for path in nodes:
            if _under_preserved(path, preserved):
                continue
            if path.is_dir():
                path.chmod(0o755)
                os.chown(path, 0, 0)
            else:
                os.chown(path, 0, 0)
    account = pwd.getpwnam("portlab")
    if preserved:
        for name in ("runs",):
            path = destination / name
            path.mkdir(parents=True, exist_ok=True)
            os.chown(path, account.pw_uid, account.pw_gid)
            path.chmod(0o700)
    else:
        set_runtime_ownership(destination, account.pw_uid, account.pw_gid)
    print(json.dumps({"installed": True, "bundle_sha256": actual}))


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["install", "scrub", "bootstrap", "verify"])
    parser.add_argument("job_id", nargs="?")
    parser.add_argument("bundle_sha256", nargs="?")
    args = parser.parse_args(argv)
    if args.command == "scrub":
        scrub()
        return
    if args.command == "bootstrap":
        bootstrap_toolchain()
        return
    if args.command == "verify":
        verify_image()
        return
    if not args.job_id or not args.bundle_sha256:
        raise SystemExit("install requires a job id and bundle digest")
    install(args.job_id, args.bundle_sha256)


if __name__ == "__main__":
    main()
