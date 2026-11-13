#!/usr/bin/env python3
"""Explicit tooling preparation. Download binary fixtures; never run project hooks.

Run once before offline integration tests. This is not a model or live proof run.
"""
import hashlib
import json
from pathlib import Path
import platform
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from harness.project_build import _installer_python
from harness.runtime import clean_env

REQUIREMENTS = ["pdm-backend==2.4.3", "uv_build==0.13.7", "setuptools==84.2.1",
                "wheel==0.45.1", "pytest==9.0.3"]


def main():
    cache_name = f"intake-fixtures-{platform.system().lower()}-{platform.machine().lower()}"
    root = ROOT / ".toolchain" / cache_name
    root.mkdir(parents=True, exist_ok=True)
    python = _installer_python(root / "installer", ROOT / ".venv/bin/python")
    wheels = root / "wheels"
    wheels.mkdir(exist_ok=True)
    env = clean_env(root)
    env["PIP_CONFIG_FILE"] = "/dev/null"
    subprocess.run([str(python), "-I", "-m", "pip", "download", "--only-binary=:all:", "--no-input",
                    "--disable-pip-version-check", "--dest", str(wheels), *REQUIREMENTS],
                   cwd=root, env=env, check=True)
    lock = {"requirements": REQUIREMENTS, "artifacts": [
        {"filename": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        for path in sorted(wheels.glob("*.whl"))]}
    (root / "lock.json").write_text(json.dumps(lock, indent=2) + "\n")


if __name__ == "__main__":
    main()
