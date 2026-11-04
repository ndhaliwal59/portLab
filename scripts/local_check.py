"""Trusted developer checks. Worker tools use their own sandboxed runner."""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from harness.runtime import clean_env, execute


def main():
    commands = {
        "build": [str(ROOT / ".venv/bin/maturin"), "build", "--locked", "--offline", "--out", "runs/local/wheels"],
        "check": [str(ROOT / ".toolchain/cargo/bin/cargo"), "check", "--manifest-path", "rust/Cargo.toml", "--locked", "--offline"],
        "clippy": [str(ROOT / ".toolchain/cargo/bin/cargo"), "clippy", "--manifest-path", "rust/Cargo.toml", "--locked", "--offline", "--", "-D", "warnings"],
    }
    name = sys.argv[1]
    result = execute(commands[name], ROOT, clean_env(), log=ROOT / f"runs/local/{name}.log")
    print(result.output)
    if name == "build" and result.returncode == 0:
        import zipfile
        wheel_path = sorted((ROOT / "runs/local/wheels").glob("*.whl"))[-1]
        with zipfile.ZipFile(wheel_path) as wheel:
            native = [n for n in wheel.namelist() if n.startswith("netaddr/_netaddr_rs") and n.endswith(".so")]
            if len(native) != 1:
                raise RuntimeError("unexpected wheel layout")
            (ROOT / "work" / native[0]).write_bytes(wheel.read(native[0]))
        print("Installed extension into work/netaddr without changing the shared interpreter.")
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
