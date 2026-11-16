"""Execute unchanged project tests using installed wheels and a private Python."""
from __future__ import annotations

import json
import hashlib
import platform
from pathlib import Path
import time
import shutil

from .project_build import BuildBlocker, isolated_environment, locked_wheels, project_env
from .runtime import ROOT


def _copy_suite(source: Path, destination: Path, contract: dict):
    suite = contract.get("tests", {})
    files = suite.get("files", [])
    if not files:
        raise BuildBlocker("tests", "test-suite-missing", "the configured project has no test files",
                           "select a test suite or supply the project's unchanged tests")
    roots = suite.get("roots", [])
    for relative in [*roots, *suite.get("support_paths", [])]:
        path = Path(relative)
        from .project_discovery import safe_path
        safe_path(source, relative)
        if path.is_absolute() or ".." in path.parts or path == Path(".") or not (source / path).exists():
            raise ValueError("test root is unsafe or missing")
        if (source / path).is_dir():
            if any(item.is_symlink() for item in (source / path).rglob("*")):
                raise ValueError("test support paths cannot contain symlinks")
            shutil.copytree(source / path, destination / path, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"))
        else:
            (destination / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / path, destination / path)
    prefix = Path(contract.get("source", {}).get("subdirectory", "."))
    for filename in (suite.get("config"), (prefix / "conftest.py").as_posix()):
        if not filename:
            continue
        path = Path(filename)
        from .project_discovery import safe_path
        safe_path(source, filename)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("test configuration path is unsafe")
        if (source / path).is_file():
            (destination / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / path, destination / path)
    selected = []
    for filename in files:
        path = Path(filename)
        from .project_discovery import safe_path
        safe_path(source, filename)
        if path.is_absolute() or ".." in path.parts or not (source / path).is_file():
            raise ValueError(f"selected test is unsafe or missing: {filename}")
        if not (destination / path).is_file():
            target = destination / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / path, target)
        selected.append(str(destination / path))
    return selected


def run_project_tests(project_root: Path, contract: dict, project_wheel: Path,
                      artifact_dir: Path, sandbox, *, tree="reference", profile=False,
                      modes=None, timeout=900):
    started = time.perf_counter()
    suite = contract.get("tests", {})
    runner = suite.get("runner")
    if runner not in {"pytest", "unittest", "doctest"}:
        raise BuildBlocker("tests", "unsupported-test-runner",
                           f"test runner {runner!r} is not registered",
                           "select pytest, unittest, or doctest in the project contract")
    if modes is None:
        modes = ("none", "cprofile", "tracemalloc") if profile else ("none",)
    modes = tuple(modes)
    if any(mode not in {"none", "cprofile", "tracemalloc"} for mode in modes):
        raise ValueError("unknown instrumentation mode")
    scratch = sandbox.scratch / f"{tree}-test-environment"
    shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(parents=True)
    wheels = [*locked_wheels(project_root, artifact_dir, group="execution"), project_wheel]
    python, _installer = isolated_environment(scratch, wheels, sandbox, name="venv")
    site = python.parent.parent / "lib/python3.12/site-packages"
    test_root = scratch / "suite"
    test_root.mkdir()
    selected = _copy_suite(project_root / tree, test_root, contract)
    # Staging an import package would make the result depend on source files.
    modules = contract.get("imports", {}).get("modules", [])
    for name in modules:
        top = name.split(".")[0]
        if (test_root / top).exists() or (test_root / (top + ".py")).exists():
            raise BuildBlocker("tests", "suite-shadows-library", top, "stage helpers without the library's import names")
    config = suite.get("config")
    # Keep model-facing failure output small. The full subprocess output is
    # still retained in the sandbox log, but default pytest tracebacks can
    # serialize enormous parser inputs and local variables back into every
    # subsequent worker turn.
    arguments = ["-q", "--tb=short", "--show-capture=no", "--import-mode=importlib", "--rootdir", str(test_root),
                 "--confcutdir", str(test_root), "-c", str(test_root / config) if config else "/dev/null",
                 "-o", f"cache_dir={scratch / 'pytest-cache'}"]
    arguments += suite.get("arguments") or selected
    environment_setup_seconds = time.perf_counter() - started
    reports = {}
    process_seconds = {}
    env = project_env(python, plugins=True)
    for mode in modes:
        log = sandbox.scratch / (f"{tree}-project-tests.log" if mode == "none"
                                 else f"{tree}-project-tests-{mode}.log")
        progress = log.with_name(log.name + ".progress.json")
        request = scratch / f"test-request-{mode}.json"
        output = scratch / f"test-result-{mode}.json"
        request.write_text(json.dumps({"runner": runner, "modules": modules, "files": selected,
            "memory_limit_bytes": 2 * 1024**3,
            "suite_root": str(test_root), "installed_site": str(site), "arguments": arguments,
            "instrumentation": mode, "progress_file": str(progress),
            "import_root": contract.get("imports", {}).get("root", "."),
            "source_files": contract.get("imports", {}).get("source_files", []),
            "test_files": suite.get("files", []), "test_roots": suite.get("roots", [])}))
        command = [str(python), "-I", str(ROOT / "harness/project_test_runner.py"), str(request), str(output)]
        test_started = time.perf_counter()
        result = sandbox.run(command, cwd=test_root, timeout=timeout, output_limit=16_000,
                             log=log, extra_env=env)
        process_seconds[mode] = time.perf_counter() - test_started
        evidence = json.loads(output.read_text()) if output.is_file() and not output.is_symlink() else {
            "passed": False, "blocker": {"stage": "tests", "code": "test-evidence-missing",
                "reason": "suite did not produce completion evidence", "remedy": "review suite failure or timeout"}}
        reports[mode] = {**evidence, "passed": evidence.get("passed") and result.returncode == 0 and not result.timed_out,
                         "returncode": result.returncode, "timed_out": result.timed_out,
                         "output": result.output, "seconds": result.seconds}
    oracle = reports["none"] if "none" in reports else reports[modes[0]]
    profiled = reports.get("cprofile") or {}
    traced = reports.get("tracemalloc") or {}
    merged = {**oracle, "runner": runner, "tests": suite.get("files", []), "python": str(python),
              "installed_site": str(site), "installer": "uv-0.9.5",
              "instrumentation_mode": "split" if len(modes) > 1 else modes[0],
              "instrumentation_modes": list(modes), "modes": reports,
              "passed": bool(oracle.get("passed")),
              "returncode": oracle.get("returncode"), "timed_out": bool(oracle.get("timed_out")),
              "output": oracle.get("output", ""), "seconds": oracle.get("seconds", 0),
              "elapsed_seconds": time.perf_counter() - started,
              "environment_setup_seconds": environment_setup_seconds,
              "test_process_seconds": sum(process_seconds.values()),
              "memory_limit_bytes": 2 * 1024**3 if platform.system() == "Linux" else None,
              "profile_conversion_seconds": sum(float(item.get("profile_conversion_seconds") or 0)
                                                for item in reports.values())}
    try:
        merged["progress"] = json.loads(progress.read_text())
    except (OSError, ValueError):
        merged["progress"] = None
    if not merged.get("passed") or merged.get("timed_out"):
        diagnostic_dir = artifact_dir / "diagnostics"
        diagnostic_dir.mkdir(parents=True, exist_ok=True)
        diagnostic_hash = hashlib.sha256(log.read_bytes() if log.is_file() else b"").hexdigest()
        diagnostic_name = f"candidate-project-tests-{diagnostic_hash[:16]}.log"
        diagnostic_path = diagnostic_dir / diagnostic_name
        if log.is_file() and not diagnostic_path.exists():
            shutil.copyfile(log, diagnostic_path)
        merged["diagnostic_artifact"] = (diagnostic_path.relative_to(project_root).as_posix()
            if diagnostic_path.is_relative_to(project_root) else str(diagnostic_path))
        merged["diagnostic_sha256"] = diagnostic_hash
        if merged.get("timed_out"):
            timeout_path = log.with_name(log.name + ".timeout.json")
            if timeout_path.is_file():
                merged["timeout_details"] = json.loads(timeout_path.read_text())
    if "cprofile" in reports:
        merged.update(hotspots=profiled.get("hotspots") or [],
                      test_profiles=profiled.get("test_profiles") or [],
                      import_profile=profiled.get("import_profile"),
                      profiler_conflicts=profiled.get("profiler_conflicts") or [],
                      provenance=profiled.get("provenance") or oracle.get("provenance") or {})
    if "tracemalloc" in reports:
        merged.update(allocation_sites=traced.get("allocation_sites") or [],
                      current_python_bytes=traced.get("current_python_bytes", 0),
                      peak_python_bytes=traced.get("peak_python_bytes", 0),
                      peak_rss_bytes=traced.get("peak_rss_bytes", 0))
    return merged
