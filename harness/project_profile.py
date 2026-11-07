"""Offline child process for whole-suite CPU, allocation, and memory profiling."""
from __future__ import annotations

import argparse
import cProfile
import importlib.util
import json
from pathlib import Path
import pstats
import resource
import sys
import platform
import tracemalloc


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--python-root", type=Path, required=True)
    parser.add_argument("--cache-root", type=Path, required=True)
    parser.add_argument("--workload", type=Path)
    parser.add_argument("tests", nargs="*")
    args = parser.parse_args(argv)
    root = args.project_root.resolve()
    sys.path.insert(0, str(args.python_root.resolve()))
    tracemalloc.start()
    profiler = cProfile.Profile()
    if args.workload:
        from .project_benchmark import run_manifest
        evidence = profiler.runcall(run_manifest, args.workload)
        outcome = 0
    else:
        import pytest
        if not args.tests:
            raise ValueError("the project has no discoverable upstream tests")
        config = next((root / name for name in
                       ("pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg")
                       if (root / name).is_file()), None)
        pytest_args = ["-q", "--tb=short",
            "-c", str(config) if config else "/dev/null", "--rootdir", str(root),
            "--confcutdir", str(root),
            "-o", f"cache_dir={args.cache_root}"]
        if importlib.util.find_spec("pytest_benchmark"):
            pytest_args.extend(["-p", "pytest_benchmark.plugin"])
            pytest_args.append("--benchmark-disable")
        pytest_args.extend(str(root / p) for p in args.tests)
        outcome = profiler.runcall(pytest.main, pytest_args)
        evidence = None
    current, peak_python = tracemalloc.get_traced_memory()
    allocation_sites = [{"path": Path(row.traceback[0].filename).relative_to(root).as_posix()
                         if Path(row.traceback[0].filename).is_relative_to(root) else None,
                         "line": row.traceback[0].lineno, "bytes": row.size,
                         "blocks": row.count}
                        for row in tracemalloc.take_snapshot().statistics("lineno")
                        if Path(row.traceback[0].filename).is_relative_to(root)]
    stats = pstats.Stats(profiler)
    functions = []
    for (filename, line, name), (primitive, calls, own, cumulative, _) in sorted(
            stats.stats.items(), key=lambda row: row[1][3], reverse=True):
        path = Path(filename)
        if not path.is_relative_to(root):
            continue
        functions.append({"path": path.relative_to(root).as_posix(), "line": line,
                          "function": name, "calls": calls, "self_seconds": own,
                          "cumulative_seconds": cumulative})
    peak_rss = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    if platform.system() == "Linux":
        peak_rss *= 1024
    print(json.dumps({"pytest_exit": int(outcome), "peak_python_bytes": peak_python,
        "current_python_bytes": current, "peak_rss_bytes": peak_rss,
        "hotspots": functions, "allocation_sites": allocation_sites,
        "workload": evidence}, sort_keys=True))
    return int(outcome)


if __name__ == "__main__":
    raise SystemExit(main())
