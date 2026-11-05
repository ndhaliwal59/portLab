#!/usr/bin/env python3
"""Run the PortLab controller with its root-only DeepSeek credential."""
from pathlib import Path
import os
import stat
import sys


ROOT = Path(__file__).resolve().parents[1]
KEY_FILE = Path.home() / ".config/portlab/deepseek_api_key"


def main():
    if not KEY_FILE.is_file():
        raise SystemExit(f"controller credential file is missing: {KEY_FILE}")
    if stat.S_IMODE(KEY_FILE.stat().st_mode) != 0o600:
        raise SystemExit("controller credential file must be mode 600")
    key = KEY_FILE.read_text().strip()
    if not key.startswith("sk-"):
        raise SystemExit("controller credential file has an unexpected format")
    os.environ["DEEPSEEK_API_KEY"] = key
    sys.path.insert(0, str(ROOT))
    from harness.cli import main as run_cli
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
