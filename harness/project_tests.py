"""Execute unchanged project tests using installed wheels and a private Python."""
from __future__ import annotations

import json
from pathlib import Path
import time
import shutil

from .project_build import BuildBlocker, PINNED_PIP_VERSION, isolated_environment, locked_wheels, project_env, _project_root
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
                      timeout=900):
    started = time.perf_counter()
    suite = contract.get("tests", {})
    runner = suite.get("runner")
    if runner not in {"pytest", "unittest", "doctest"}:
        raise BuildBlocker("tests", "unsupported-test-runner",
                           f"test runner {runner!r} is not registered",
                           "select pytest, unittest, or doctest in the project contract")
    scratch = sandbox.scratch / f"{tree}-test-environment"
    shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(parents=True)
    wheels = [*locked_wheels(project_root, artifact_dir, group="execution"), project_wheel]
    python, installer = isolated_environment(scratch, wheels, sandbox, name="venv")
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
    arguments += selected
    request = scratch / "test-request.json"
    request.write_text(json.dumps({"runner": runner, "modules": modules, "files": selected,
        "suite_root": str(test_root), "installed_site": str(site), "arguments": arguments,
        "profile": profile, "import_root": contract.get("imports", {}).get("root", "."),
        "source_files": contract.get("imports", {}).get("source_files", []),
        "test_files": suite.get("files", []), "test_roots": suite.get("roots", [])}))
    output = scratch / "test-result.json"
    command = [str(python), "-I", str(ROOT / "harness/project_test_runner.py"), str(request), str(output)]
    env = project_env(python, plugins=True)
    test_started = time.perf_counter()
    result = sandbox.run(command, cwd=test_root, timeout=timeout, output_limit=16_000,
                         log=sandbox.scratch / f"{tree}-project-tests.log", extra_env=env)
    test_process_seconds = time.perf_counter() - test_started
    evidence = json.loads(output.read_text()) if output.is_file() and not output.is_symlink() else {
        "passed": False, "blocker": {"stage": "tests", "code": "test-evidence-missing",
            "reason": "suite did not produce completion evidence", "remedy": "review suite failure or timeout"}}
    return {**evidence, "passed": evidence["passed"] and result.returncode == 0 and not result.timed_out,
            "runner": runner, "returncode": result.returncode, "timed_out": result.timed_out,
            "output": result.output, "seconds": result.seconds,
            "elapsed_seconds": time.perf_counter() - started,
            "environment_setup_seconds": max(0.0, test_started - started),
            "test_process_seconds": test_process_seconds,
            "tests": suite.get("files", []), "python": str(python),
            "installed_site": str(site), "installer": f"pip-{PINNED_PIP_VERSION}"}
