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
import zipfile
from urllib.request import urlopen


PYTHON_VERSION = "3.12.6"
# SHA-256 from the Python release's own SPDX manifest.
PYTHON_SHA256 = "1999658298cf2fb837dffed8ff3c033ef0c98ef20cf73c5d5f66bed5ab89697c"
UV_VERSION = "0.9.5"
UV_ARCHIVE_SHA256 = "2cf10babba653310606f8b49876cfb679928669e7ddaa1fb41fb00ce73e64f66"
UV_BINARY_SHA256 = "d3dc3ca8e29337dd602a9a4df9e6edb15ebc52aed91461debeedb96939dc4ce0"
UV_ARCHIVE_URL = "https://github.com/astral-sh/uv/releases/download/0.9.5/uv-x86_64-unknown-linux-gnu.tar.gz"
PYPROJECT_HOOKS_VERSION = "1.2.0"
PYPROJECT_HOOKS_SHA256 = "9e5c6bfa8dcc30091c74b0cf803c81fdd29d94f01992a7707bc97babb1141913"
PYPROJECT_HOOKS_URL = ("https://files.pythonhosted.org/packages/bd/24/12818598c362d7f300f18e74db45963dbcb85150324092410c8b49405e42/"
                       "pyproject_hooks-1.2.0-py3-none-any.whl")
PY_SPY_VERSION = "0.4.2"
PY_SPY_WHEEL_SHA256 = "aeb0323409199c785f730645e9f4bb7a7b9ca2c481f2c331a55642b5d13fa52f"
PY_SPY_WHEEL_URL = ("https://files.pythonhosted.org/packages/f9/34/"
    "dd7d3c763a00b7b965e25a5eab0acd1a345dbaf0f45fffe595278873a1c0/"
    "py_spy-0.4.2-py2.py3-none-manylinux_2_5_x86_64.manylinux1_x86_64.whl")
FINGERPRINT_FIELDS = ("os", "arch", "python", "rust", "requirements_lock_sha256",
                      "cargo_locks", "uv", "pyproject_hooks", "py_spy")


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
    run(["make", "-j" + str(os.cpu_count() or 2)],
        env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(home)}, cwd=source)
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
                     "harness/templates/project-pyo3/Cargo.lock",
                     "harness/templates/discovery-calibration/Cargo.lock",
                     "harness/templates/native-catalog/Cargo.lock"):
        locks[manifest] = _file_sha256(root / manifest)
    return {"schema": 1, "os": sys.platform, "arch": os.uname().machine,
            "bootstrap_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "python": PYTHON_VERSION,
            "requirements_lock_sha256": _file_sha256(root / "requirements.lock"),
            "rust": "1.99.1", "cargo_locks": locks,
            "uv": {"version": UV_VERSION, "sha256": UV_BINARY_SHA256},
            "pyproject_hooks": {"version": PYPROJECT_HOOKS_VERSION, "sha256": PYPROJECT_HOOKS_SHA256},
            "py_spy": {"version": PY_SPY_VERSION, "wheel_sha256": PY_SPY_WHEEL_SHA256}}


def toolchain_compatible(stamp, identity):
    """Pins and locks must match. The bootstrap script hash may change with the uploaded source."""
    return isinstance(stamp, dict) and isinstance(identity, dict) and all(
        stamp.get(key) == identity.get(key) for key in FINGERPRINT_FIELDS)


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
        return {"python", "venv", "uv", "hooks", "pip", "rust", "cargo", "py_spy", "ownership"}
    rerun = set()
    if steps.get("pip") != identity["requirements_lock_sha256"]:
        rerun.add("pip")
    if steps.get("uv") != identity["uv"]:
        rerun.add("uv")
    if steps.get("hooks") != identity["pyproject_hooks"]:
        rerun.add("hooks")
    if steps.get("cargo") != identity["cargo_locks"]:
        rerun.add("cargo")
    if any((steps.get("py_spy") or {}).get(key) != value
           for key, value in identity["py_spy"].items()):
        rerun.add("py_spy")
    if steps.get("rust") != identity["rust"]:
        rerun.add("rust")
    if stamp.get("ownership") != "full":
        rerun.add("ownership")
    return rerun


def install_py_spy(root: Path):
    """Install the pinned standalone Linux binary in the baked toolchain."""
    downloads = root / ".toolchain/downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    wheel = downloads / "py_spy-0.4.2-manylinux-x86_64.whl"
    if not wheel.is_file() or _file_sha256(wheel) != PY_SPY_WHEEL_SHA256:
        request = urlopen(PY_SPY_WHEEL_URL, timeout=60)
        temporary = wheel.with_suffix(".download")
        digest = hashlib.sha256()
        with temporary.open("wb") as output:
            while True:
                chunk = request.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                output.write(chunk)
        request.close()
        if digest.hexdigest() != PY_SPY_WHEEL_SHA256:
            temporary.unlink(missing_ok=True)
            raise RuntimeError("downloaded py-spy wheel failed SHA-256 verification")
        temporary.replace(wheel)
    destination = root / ".toolchain/py-spy"
    destination.mkdir(parents=True, exist_ok=True)
    binary = destination / "py-spy"
    with zipfile.ZipFile(wheel) as archive:
        script_name = next((name for name in archive.namelist()
                            if name.endswith(".data/scripts/py-spy")), None)
        if script_name is None:
            raise RuntimeError("pinned py-spy wheel has no standalone executable")
        binary.write_bytes(archive.read(script_name))
    binary.chmod(0o755)
    version = subprocess.check_output([str(binary), "--version"], text=True, timeout=30).strip()
    if version != "py-spy " + PY_SPY_VERSION:
        raise RuntimeError("installed py-spy does not match its pinned version")
    if _file_sha256(binary) == "":
        raise RuntimeError("installed py-spy binary could not be fingerprinted")
    return binary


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


def _download_verified(url, destination: Path, digest: str):
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_file() and hashlib.sha256(destination.read_bytes()).hexdigest() == digest:
        return destination
    temporary = destination.with_suffix(destination.suffix + ".download")
    request = urlopen(url, timeout=120)
    hasher = hashlib.sha256()
    try:
        with temporary.open("wb") as output:
            while True:
                chunk = request.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
                output.write(chunk)
    finally:
        request.close()
    temporary.chmod(0o644)
    if hasher.hexdigest() != digest:
        temporary.unlink(missing_ok=True)
        raise RuntimeError(f"download failed SHA-256 verification: {destination.name}")
    temporary.replace(destination)
    return destination


def install_uv(root: Path):
    """Install the pinned standalone uv binary. The digest is part of the image fingerprint."""
    binary = root / ".toolchain" / "uv" / "uv"
    if binary.is_file() and hashlib.sha256(binary.read_bytes()).hexdigest() == UV_BINARY_SHA256:
        return binary
    archive = _download_verified(UV_ARCHIVE_URL, root / ".toolchain/downloads/uv-x86_64-unknown-linux-gnu.tar.gz",
                                 UV_ARCHIVE_SHA256)
    binary.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:gz") as package:
        member = next(item for item in package.getmembers() if item.name.endswith("/uv") and item.isfile())
        payload = package.extractfile(member).read()
    if hashlib.sha256(payload).hexdigest() != UV_BINARY_SHA256:
        raise RuntimeError("extracted uv binary failed SHA-256 verification")
    temporary = binary.with_suffix(".download")
    temporary.write_bytes(payload)
    temporary.chmod(0o755)
    temporary.replace(binary)
    return binary


def hook_wheel(root: Path):
    return _download_verified(PYPROJECT_HOOKS_URL,
                              root / ".toolchain/downloads/pyproject_hooks-1.2.0-py3-none-any.whl",
                              PYPROJECT_HOOKS_SHA256)


def install_hook_tools(root: Path, uv: Path, python: Path, env):
    """Private interpreter whose only extra package is the pinned hook caller."""
    wheel = hook_wheel(root)
    location = root / ".toolchain" / "hook-tools"
    tool = location / "bin/python"
    tool_env = {**env, "UV_NO_CONFIG": "1", "UV_PYTHON_DOWNLOADS": "never",
                "UV_OFFLINE": "1", "UV_CACHE_DIR": str(root / ".toolchain/uv-cache")}
    if not tool.is_file():
        run([str(uv), "venv", "--python", str(python), str(location)], env=tool_env, cwd=root)
    run([str(uv), "pip", "install", "--offline", "--no-deps", "--no-index", "--link-mode", "copy",
         "--python", str(tool), str(wheel)], env=tool_env, cwd=root)
    return tool


def bootstrap(root: Path, *, check=False):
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
    if check:
        if not toolchain_compatible(load_stamp(root), identity) or not python_runs(python_bin):
            raise RuntimeError("baked toolchain is incompatible with the uploaded harness")
        stamp = load_stamp(root)
        binary = root / ".toolchain/py-spy/py-spy"
        recorded = (stamp.get("steps") or {}).get("py_spy") or {}
        version_ok = False
        if binary.is_file():
            try:
                version_ok = subprocess.check_output([str(binary), "--version"], text=True,
                    timeout=30).strip() == "py-spy " + PY_SPY_VERSION
            except (OSError, subprocess.SubprocessError):
                pass
        if (not version_ok or recorded.get("version") != PY_SPY_VERSION or
                recorded.get("wheel_sha256") != PY_SPY_WHEEL_SHA256 or
                recorded.get("binary_sha256") != _file_sha256(binary)):
            raise RuntimeError("baked py-spy version or binary digest is incompatible")
        print("Linux controller toolchain is compatible.", flush=True)
        return
    current_stamp = load_stamp(root)
    pending = steps_to_run(current_stamp, identity, python_ok=python_runs(python_bin))
    if ((current_stamp.get("steps") or {}).get("py_spy") or {}).get("binary_sha256") != _file_sha256(
            root / ".toolchain/py-spy/py-spy"):
        pending.add("py_spy")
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
    uv = None
    if pending & {"uv", "hooks", "pip"}:
        uv = install_uv(root)
        _record_step(root, identity, "uv", identity["uv"])
    if "hooks" in pending or "pip" in pending:
        install_hook_tools(root, uv or install_uv(root), python, env)
        _record_step(root, identity, "hooks", identity["pyproject_hooks"])
    if "pip" in pending:
        run([str(uv or install_uv(root)), "pip", "sync", "--python", str(venv / "bin/python"),
             str(root / "requirements.lock")],
            env={**env, "UV_NO_CONFIG": "1", "UV_PYTHON_DOWNLOADS": "never"}, cwd=root)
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
                         "harness/templates/project-pyo3/Cargo.toml",
                         "harness/templates/discovery-calibration/Cargo.toml",
                         "harness/templates/native-catalog/Cargo.toml"):
            run([str(cargo_bin / "cargo"), "fetch", "--locked", "--manifest-path", str(root / manifest)],
                env=env, cwd=root)
        _record_step(root, identity, "cargo", identity["cargo_locks"])
    if "py_spy" in pending:
        binary = install_py_spy(root)
        _record_step(root, identity, "py_spy", {**identity["py_spy"],
            "binary_sha256": _file_sha256(binary)})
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
    parser.add_argument("--check", action="store_true",
                        help="validate the baked toolchain without installing packages")
    args = parser.parse_args(argv)
    bootstrap(args.root, check=args.check)


if __name__ == "__main__":
    main()
