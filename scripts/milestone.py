"""Commit an implementation milestone; no remote or history operations."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
M0 = [".gitignore", ".python-version", "pyproject.toml", "requirements.in", "requirements.lock",
      "rust", "rust-toolchain.toml", "upstream", "work", "AGENTS.md", "docs/PLAN.md",
      "docs/MILESTONES.md", "docs/upstream-lock.json", "harness/__init__.py", "harness/runtime.py",
      "harness/cli.py", "scripts/bootstrap.py", "scripts/milestone.py"]
PATHS = {"M0": M0, "M1": [".coveragerc", "harness/runtime.py", "harness/analysis", "harness/cli.py", "tests/characterization", "tests/test_analysis.py", "docs/analysis", "docs/MILESTONES.md", "scripts/milestone.py"],
         "M2": ["harness/differential.py", "harness/oracle.py", "harness/domains.py", "scripts/sanity_port.py", "tests/differential", "rust/src", "work/netaddr", "docs/MILESTONES.md"],
         "M3": ["PORTING.md", "harness/prompts", "docs/MILESTONES.md"],
         "M4": ["harness", "tests", "scripts", "README.md", "docs", "rust", ".gitignore", "pyproject.toml", "requirements.in", "requirements.lock", "PORTING.md"]}


PATHS["M1"].append(".gitignore")


def main():
    name = sys.argv[1]
    if name not in PATHS:
        raise SystemExit("expected M0, M1, M2, M3 or M4")
    subprocess.run(["git", "add", "--", *PATHS[name]], cwd=ROOT, check=True)
    subprocess.run(["git", "commit", "-m", f"{name}: " + {"M0": "pin upstream and establish local baseline", "M1": "analyze API dependencies and characterize behavior", "M2": "prove isolated Rust differential testing", "M3": "document porting and review contracts", "M4": "build and test constrained single-worker harness"}[name]], cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
