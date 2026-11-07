#!/usr/bin/env python3
"""Reproduce the pinned Ubuntu controller toolchain without starting a worker."""
import argparse
import hashlib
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


def bootstrap(root: Path):
    if sys.platform != "linux" or os.uname().machine != "x86_64":
        raise RuntimeError("cloud bootstrap supports Ubuntu x86_64 only")
    root = root.resolve()
    toolchain = root / ".toolchain"
    cargo_home = ensure_writable_directory(toolchain / "cargo")
    rustup_home = ensure_writable_directory(toolchain / "rustup")
    cargo_bin = ensure_writable_directory(cargo_home / "bin")
    home = toolchain / "home"
    ensure_writable_directory(home)
    env = {"PATH": f"{cargo_bin}:/usr/local/bin:/usr/bin:/bin", "HOME": str(home),
           "CARGO_HOME": str(cargo_home), "RUSTUP_HOME": str(rustup_home),
           "CARGO_NET_OFFLINE": "false", "PYO3_USE_ABI3_FORWARD_COMPATIBILITY": "1"}
    python = install_python(root)
    venv = ensure_venv(root, python, env)
    run([str(venv / "bin/python"), "-m", "pip", "install", "--disable-pip-version-check",
         "-r", str(root / "requirements.lock")], env=env, cwd=root)
    system_rustup = shutil.which("rustup")
    if not system_rustup:
        raise RuntimeError("Ubuntu rustup package is required by cloud-init")
    rustup = cargo_bin / "rustup"
    if not rustup.exists():
        rustup.symlink_to(system_rustup)
    for proxy in ("cargo", "rustc", "rustdoc", "rustfmt", "cargo-clippy", "clippy-driver"):
        path = cargo_bin / proxy
        if not path.exists():
            path.symlink_to("rustup")
    run([str(rustup), "toolchain", "install", "1.99.1", "--profile", "minimal",
         "--component", "clippy", "--component", "rustfmt"], env=env, cwd=root)
    run([str(rustup), "default", "1.99.1"], env=env, cwd=root)
    for manifest in ("rust/Cargo.toml", "harness/templates/construct-pyo3/Cargo.toml",
                     "harness/templates/project-pyo3/Cargo.toml"):
        run([str(cargo_bin / "cargo"), "fetch", "--locked", "--manifest-path", str(root / manifest)],
            env=env, cwd=root)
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
