from dataclasses import asdict
import platform
import sys
from .runtime import ROOT, assert_upstream
from .sandbox import sandbox_for
from .verify import scan


def doctor(root=ROOT):
    result = {"platform": platform.platform(), "python": sys.version.split()[0], "checks": {}, "live_calls": 0}
    assert_upstream(root)
    for name, path in {"cargo": ROOT / ".toolchain/cargo/bin/cargo", "python": ROOT / ".venv/bin/python",
                       "maturin": ROOT / ".venv/bin/maturin"}.items():
        if not path.exists():
            raise RuntimeError(f"missing {name}; run scripts/bootstrap.py")
    sandbox = sandbox_for(root, [root / "rust", root / "work", root / "rust-toolchain.toml", root / "pyproject.toml"], [], root / "runs/doctor")
    sandbox.preflight()
    probe = "import os,socket; assert 'DEEPSEEK_API_KEY' not in os.environ; s=socket.socket();\ntry: s.connect(('127.0.0.1',9))\nexcept PermissionError: print('network denied')\nelse: raise RuntimeError('network sandbox absent')"
    result["checks"]["isolation"] = asdict(sandbox.run([str(ROOT / ".venv/bin/python"), "-c", probe]))
    result["checks"]["source_scan"] = scan(root)
    result["passed"] = result["checks"]["isolation"]["returncode"] == 0 and not result["checks"]["source_scan"]
    return result
