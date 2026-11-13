#!/usr/bin/env python3
"""Reproduce the pinned Ubuntu controller toolchain without starting a worker."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import time
from urllib.request import urlopen


PYTHON_VERSION = "3.12.6"
# SHA-256 from the Python release's own SPDX manifest.
PYTHON_SHA256 = "1999658298cf2fb837dffed8ff3c033ef0c98ef20cf73c5d5f66bed5ab89697c"


def install_python(root: Path):
    if (root / ".python-version").read_text().strip() != PYTHON_VERSION:
        raise RuntimeError("cloud Python pin differs from the repository's .python-version")
    prefix = root / ".toolchain" / ("python-" + PYTHON_VERSION)
    python = prefix / "bin/python3.12"
    if python.is_file():
        if subprocess.check_output([str(python), "--version"], text=True).strip() != "Python " + PYTHON_VERSION:
            raise RuntimeError("installed cloud Python does not match the pinned release")
        return python
    downloads = root / ".toolchain/downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    home = root / ".toolchain/home"
    home.mkdir(parents=True, exist_ok=True)
    archive = downloads / ("Python-" + PYTHON_VERSION + ".tar.xz")
    if not archive.is_file() or hashlib.sha256(archive.read_bytes()).hexdigest() != PYTHON_SHA256:
        request = urlopen("https://www.python.org/ftp/python/" + PYTHON_VERSION + "/Python-" +
                          PYTHON_VERSION + ".tar.xz", timeout=60)
        digest = hashlib.sha256()
        temporary = archive.with_suffix(".download")
        with temporary.open("wb") as output:
            while True:
                chunk = request.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                output.write(chunk)
        request.close()
        temporary.chmod(0o600)
        if digest.hexdigest() != PYTHON_SHA256:
            temporary.unlink(missing_ok=True)
            raise RuntimeError("downloaded CPython source failed SHA-256 verification")
        temporary.replace(archive)
    source_root = root / ".toolchain/build-python"
    shutil.rmtree(source_root, ignore_errors=True)
    source_root.mkdir(parents=True)
    with tarfile.open(archive, "r:xz") as package:
        package.extractall(source_root, filter="data")
    source = source_root / ("Python-" + PYTHON_VERSION)
    run(["./configure", "--prefix=" + str(prefix), "--with-ensurepip=install"],
        env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(home)}, cwd=source)
    run(["make", "-j2"], env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(home)}, cwd=source)
    run(["make", "altinstall"], env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(home)}, cwd=source)
    if subprocess.check_output([str(python), "--version"], text=True).strip() != "Python " + PYTHON_VERSION:
        raise RuntimeError("built cloud Python does not match the pinned release")
    shutil.rmtree(source_root, ignore_errors=True)
    return python


def run(argv, *, env, cwd):
    print("+", " ".join(argv), flush=True)
    subprocess.run(argv, cwd=cwd, env=env, check=True)


def ensure_venv(root: Path, python: Path, env):
    venv = root / ".venv"
    if (venv / "bin/python").is_file() and any(
            path.exists() and not os.access(path, os.W_OK | os.X_OK)
            for path in (venv / "bin", venv / "lib", venv / "include")):
        for name in ("bin", "lib", "lib64", "include"):
            old = venv / name
            if old.exists():
                old.rename(venv / (".portlab-old-" + name + "-" + str(time.time_ns())))
        (venv / "pyvenv.cfg").unlink(missing_ok=True)
    if not (venv / "bin/python").is_file():
        run([str(python), "-m", "venv", str(venv)], env=env, cwd=root)
    return venv


def ensure_writable_directory(path: Path):
    if path.exists() and not os.access(path, os.W_OK | os.X_OK):
        path.rename(path.with_name(path.name + ".portlab-old-" + str(time.time_ns())))
    path.mkdir(parents=True, exist_ok=True)
    return path



SYSTEM_BUILD_PACKAGES = [
    "build-essential", "libssl-dev", "zlib1g-dev", "libbz2-dev",
    "libreadline-dev", "libsqlite3-dev", "libffi-dev", "liblzma-dev",
    "libncursesw5-dev", "libgdbm-dev", "libnss3-dev", "tk-dev", "uuid-dev",
]

def ensure_build_prerequisites(env, cwd):
    """Install the compiler and headers needed by the pinned CPython source build."""
    if shutil.which("cc") and shutil.which("make"):
        return False
    apt_get = shutil.which("apt-get")
    if not apt_get:
        raise RuntimeError("Linux Python bootstrap requires cc/make or apt-get to install build prerequisites")
    if os.geteuid() != 0:
        raise RuntimeError("Linux Python bootstrap must run as root to install missing build prerequisites")
    install_env = {**env, "DEBIAN_FRONTEND": "noninteractive"}
    run([apt_get, "update"], env=install_env, cwd=cwd)
    run([apt_get, "install", "-y", *SYSTEM_BUILD_PACKAGES], env=install_env, cwd=cwd)
    if not (shutil.which("cc") and shutil.which("make")):
        raise RuntimeError("apt-get completed but cc/make are still unavailable")
    return True


def platform_rustup_home(toolchain: Path):
    """Keep Rustup's target-specific toolchains separate from transferred hosts."""
    return toolchain / f"rustup-{sys.platform}-{os.uname().machine}"

def install_rustup_proxies(cargo_bin: Path):
    """Replace any cached host binaries with shims for the system Linux Rustup."""
    system_path = "/usr/local/bin:/usr/bin:/bin"
    system_rustup = shutil.which("rustup", path=system_path)
    if not system_rustup:
        raise RuntimeError("Ubuntu rustup package is required by cloud-init")
    rustup = cargo_bin / "rustup"
    for path, target in [(rustup, system_rustup), *
                         [(cargo_bin / name, "rustup") for name in
                          ("cargo", "rustc", "rustdoc", "rustfmt", "cargo-clippy", "clippy-driver")]]:
        if path.is_symlink() or path.exists():
            path.unlink()
        path.symlink_to(target)
    return rustup

def stamp_path(root: Path):
    return root / ".toolchain" / "portlab-ready.json"


def load_stamp(root: Path):
    path = stamp_path(root)
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError:
        return {}


def write_stamp(root: Path, stamp):
    path = stamp_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(stamp, indent=2, sort_keys=True) + "\n")
    temporary.replace(path)


def _file_sha256(path: Path):
    if not path.is_file():
        return ""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def stamp_identity(root: Path):
    locks = {}
    for manifest in ("harness/templates/construct-pyo3/Cargo.lock",
                     "harness/templates/project-pyo3/Cargo.lock"):
        locks[manifest] = _file_sha256(root / manifest)
    return {"schema": 1, "os": sys.platform, "arch": os.uname().machine,
            "bootstrap_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "python": PYTHON_VERSION,
            "requirements_lock_sha256": _file_sha256(root / "requirements.lock"),
            "rust": "1.99.1", "cargo_locks": locks}


def python_runs(python: Path):
    if not python.is_file():
        return False
    try:
        version = subprocess.check_output([str(python), "--version"], text=True, timeout=30).strip()
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False
    return version == "Python " + PYTHON_VERSION


def steps_to_run(stamp, identity, *, python_ok):
    """Return the bootstrap steps a stamp still needs. An identity change reruns all."""
    steps = stamp.get("steps") or {}
    identity_changed = any(stamp.get(key) != identity.get(key) for key in
                           ("schema", "os", "arch", "bootstrap_sha256", "python"))
    if identity_changed or not python_ok:
        return {"python", "venv", "pip", "rust", "cargo", "ownership"}
    rerun = set()
    if steps.get("pip") != identity["requirements_lock_sha256"]:
        rerun.add("pip")
    if steps.get("cargo") != identity["cargo_locks"]:
        rerun.add("cargo")
    if steps.get("rust") != identity["rust"]:
        rerun.add("rust")
    if stamp.get("ownership") != "full":
        rerun.add("ownership")
    return rerun


def mark_ownership(root: Path):
    stamp = load_stamp(root)
    stamp["ownership"] = "full"
    write_stamp(root, stamp)


def _record_step(root: Path, identity, name, value):
    stamp = load_stamp(root)
    for key, item in identity.items():
        stamp[key] = item
    stamp.setdefault("steps", {})[name] = value
    write_stamp(root, stamp)


def chown_runtime_tree(root: Path):
    if os.geteuid() != 0:
        return False
    import pwd
    account = pwd.getpwnam("portlab")
    for name in (".toolchain", ".venv"):
        path = root / name
        if not path.exists():
            continue
        for child in path.rglob("*"):
            os.chown(child, account.pw_uid, account.pw_gid, follow_symlinks=False)
        os.chown(path, account.pw_uid, account.pw_gid)
    mark_ownership(root)
    return True


def bootstrap(root: Path):
    if sys.platform != "linux" or os.uname().machine != "x86_64":
        raise RuntimeError("cloud bootstrap supports Ubuntu x86_64 only")
    root = root.resolve()
    toolchain = root / ".toolchain"
    cargo_home = ensure_writable_directory(toolchain / "cargo")
    rustup_home = ensure_writable_directory(platform_rustup_home(toolchain))
    cargo_bin = ensure_writable_directory(cargo_home / "bin")
    home = toolchain / "home"
    ensure_writable_directory(home)
    env = {"PATH": f"{cargo_bin}:/usr/local/bin:/usr/bin:/bin", "HOME": str(home),
           "CARGO_HOME": str(cargo_home), "RUSTUP_HOME": str(rustup_home),
           "CARGO_NET_OFFLINE": "false", "PYO3_USE_ABI3_FORWARD_COMPATIBILITY": "1"}
    identity = stamp_identity(root)
    python_bin = root / ".toolchain" / ("python-" + PYTHON_VERSION) / "bin/python3.12"
    pending = steps_to_run(load_stamp(root), identity, python_ok=python_runs(python_bin))
    if not pending:
        print("Linux controller toolchain stamp is current.", flush=True)
        return
    if pending & {"python", "venv", "pip"}:
        ensure_build_prerequisites(env, root)
    if "python" in pending:
        python = install_python(root)
        if not python_runs(python):
            raise RuntimeError("built cloud Python does not execute")
        _record_step(root, identity, "python", PYTHON_VERSION)
    else:
        python = python_bin
    if "venv" in pending or "pip" in pending:
        venv = ensure_venv(root, python, env)
        _record_step(root, identity, "venv", PYTHON_VERSION)
    else:
        venv = root / ".venv"
    if "pip" in pending:
        run([str(venv / "bin/python"), "-m", "pip", "install", "--disable-pip-version-check",
             "-r", str(root / "requirements.lock")], env=env, cwd=root)
        _record_step(root, identity, "pip", identity["requirements_lock_sha256"])
    if pending & {"rust", "cargo"}:
        rustup = install_rustup_proxies(cargo_bin)
    if "rust" in pending:
        run([str(rustup), "toolchain", "install", "1.99.1", "--profile", "minimal",
             "--component", "clippy", "--component", "rustfmt"], env=env, cwd=root)
        run([str(rustup), "default", "1.99.1"], env=env, cwd=root)
        _record_step(root, identity, "rust", "1.99.1")
    if "cargo" in pending:
        for manifest in ("harness/templates/construct-pyo3/Cargo.toml",
                         "harness/templates/project-pyo3/Cargo.toml"):
            run([str(cargo_bin / "cargo"), "fetch", "--locked", "--manifest-path", str(root / manifest)],
                env=env, cwd=root)
        _record_step(root, identity, "cargo", identity["cargo_locks"])
    if "ownership" in pending:
        chown_runtime_tree(root)
    env["CARGO_NET_OFFLINE"] = "true"
    run([str(venv / "bin/python"), "-m", "harness.cli", "--help"], env=env, cwd=root)
    scratch = root / "runs"
    scratch.mkdir(exist_ok=True)
    scratch.chmod(0o700)
    print("Linux controller ready. No model calls were made.", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    bootstrap(args.root)


if __name__ == "__main__":
    main()
