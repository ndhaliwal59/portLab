"""Execute unchanged project tests using installed wheels and a private Python."""
from __future__ import annotations

import json
import hashlib
import platform
from pathlib import Path
import time
import shutil
import tarfile

from .project_build import (BuildBlocker, isolated_environment, locked_wheels, project_env,
                            without_project_wheel)
from .runtime import ROOT


def _import_tops(contract: dict) -> set[str]:
    modules = contract.get("imports", {}).get("modules", [])
    return {name.split(".")[0] for name in modules if isinstance(name, str) and name}


def _staged_suite_path(relative: str, import_tops: set[str]) -> Path:
    """Keep in-package tests from occupying the installed library's import name."""
    path = Path(relative)
    if path.parts and path.parts[0] in import_tops:
        return Path("_portlab_upstream_tests") / path
    return path


def staged_pytest_node_ids(node_ids, contract):
    """Translate approved source-relative node IDs into staged pytest arguments."""
    import_tops = _import_tops(contract)
    result = []
    for node_id in node_ids:
        source, separator, case = node_id.partition("::")
        result.append(_staged_suite_path(source, import_tops).as_posix() + separator + case)
    return result


def _copy_pinned_support(archive, expected, destination, *, root, label, max_members=512):
    if hashlib.sha256(archive.read_bytes()).hexdigest() != expected:
        raise ValueError(f"pinned {label} test support changed")
    with tarfile.open(archive, "r:gz") as bundle:
        members = bundle.getmembers()
        if len(members) > max_members:
            raise ValueError(f"pinned {label} test support contains too many files")
        unpacked = 0
        for member in members:
            relative = Path(member.name)
            if (relative.is_absolute() or ".." in relative.parts or not relative.parts
                    or relative.parts[0] != root or member.issym() or member.islnk()
                    or not (member.isdir() or member.isfile())):
                raise ValueError(f"pinned {label} test support contains an unsafe path")
            if member.isdir():
                continue
            unpacked += member.size
            if unpacked > 4 * 1024 * 1024:
                raise ValueError(f"pinned {label} test support is too large")
            stream = bundle.extractfile(member)
            if stream is None:
                raise ValueError(f"pinned {label} test support is incomplete")
            content = stream.read()
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                if target.is_symlink() or not target.is_file() or target.read_bytes() != content:
                    raise ValueError(f"{label} sdist tests differ from their pinned upstream support")
            else:
                target.write_bytes(content)


def _copy_suite(source: Path, destination: Path, contract: dict):
    suite = contract.get("tests", {})
    files = suite.get("files", [])
    if not files:
        raise BuildBlocker("tests", "test-suite-missing", "the configured project has no test files",
                           "select a test suite or supply the project's unchanged tests")
    roots = suite.get("roots", [])
    import_tops = _import_tops(contract)
    for relative in [*roots, *suite.get("support_paths", [])]:
        path = Path(relative)
        from .project_discovery import safe_path
        safe_path(source, relative)
        if path.is_absolute() or ".." in path.parts or path == Path(".") or not (source / path).exists():
            raise ValueError("test root is unsafe or missing")
        # The import package itself is supplied by the installed wheel.
        if path.parts and path.parts[0] in import_tops and path.as_posix() == path.parts[0]:
            continue
        staged = _staged_suite_path(relative, import_tops)
        if (source / path).is_dir():
            if any(item.is_symlink() for item in (source / path).rglob("*")):
                raise ValueError("test support paths cannot contain symlinks")
            shutil.copytree(source / path, destination / staged, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"))
        else:
            (destination / staged).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / path, destination / staged)
    # PyPI's Construct 2.10.70 sdist omits test support files used by its own
    # selected tests. Restore the missing files from the matching upstream tag;
    # keep the pinned library source tree immutable and verify the complete
    # supplement against the exact Git commit used for the release.
    distribution = contract.get("distribution", {})
    selected_sources = [source / filename for filename in files]
    needs_construct_helper = (
        str(distribution.get("name", "")).lower().replace("_", "-") == "construct"
        and distribution.get("version") == "2.10.70"
        and not (source / "tests/declarativeunittest.py").exists()
        and any(path.is_file() and "tests.declarativeunittest" in path.read_text(
            encoding="utf-8", errors="replace") for path in selected_sources))
    if needs_construct_helper:
        archive = Path(__file__).parent / "test_support/construct-2.10.70-tests.tar.gz"
        expected = "4210267972ea26ff5b689c18c065ee00942766b96bf853e57309a22c7302df3f"
        _copy_pinned_support(archive, expected, destination, root="tests", label="Construct", max_members=128)
    # JMESPath 1.1.0's sdist includes the test modules but omits their shared
    # helper and compliance corpus. The pinned upstream commit has identical
    # bytes for all eight library modules and six published test modules.
    if (str(distribution.get("name", "")).lower() == "jmespath"
            and distribution.get("version") == "1.1.0"
            and "tests/test_compliance.py" in files):
        _copy_pinned_support(
            Path(__file__).parent / "test_support/jmespath-1.1.0-tests.tar.gz",
            "c82749a18790dc3872b996b1857dde5375665868a2ffdcffd2b81f276498ff0d", destination,
            root="tests", label="JMESPath", max_members=32)
    # The Toml release's CI cloned the conformance corpus separately. Its
    # sdist contains the test code but omits those data files. Restore the
    # hash-pinned release-era corpus only for this reviewed release/suite.
    if (str(distribution.get("name", "")).lower() == "toml"
            and distribution.get("version") == "0.10.2"
            and "tests/test_api.py" in files
            and not (source / "toml-test/tests").is_dir()):
        _copy_pinned_support(
            Path(__file__).parent / "test_support/toml-0.10.2-corpus.tar.gz",
            "4d6cec7c344d8546cd68136a5e4f0843f4f9b03bcc82045a8f4fc8556fa1a5fc", destination,
            root="toml-test", label="Toml")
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
        staged = destination / _staged_suite_path(filename, import_tops)
        if not staged.is_file():
            staged.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / path, staged)
        selected.append(str(staged))
    return selected


def _install_package_tests(selected, suite_root: Path, site: Path, contract: dict):
    """Place in-package tests under their installed package to preserve imports.

    Relocating ``h11/tests`` to a synthetic top-level package breaks upstream
    tests that use relative imports such as ``from .._events import Request``.
    Copying the staged tests into the isolated environment keeps their package
    context while those imports resolve to the wheel under test.
    """
    import_tops = _import_tops(contract)
    remap = {}
    for root in (contract.get("tests", {}).get("roots") or []):
        path = Path(root)
        if len(path.parts) < 2 or path.parts[0] not in import_tops:
            continue
        staged_root = Path("_portlab_upstream_tests") / path
        staged_source = suite_root / staged_root
        if not staged_source.is_dir():
            continue
        package_root = site / path.parts[0]
        if not package_root.is_dir():
            continue
        installed_root = package_root.joinpath(*path.parts[1:])
        shutil.copytree(staged_source, installed_root, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"))
        remap[staged_root.as_posix()] = installed_root

    if not remap:
        return selected
    rewritten = []
    for item in selected:
        path, separator, suffix = item.partition("::")
        original_path = path
        candidate = Path(path)
        if candidate.is_absolute():
            try:
                path = candidate.relative_to(suite_root).as_posix()
            except ValueError:
                pass
        for staged, installed in remap.items():
            if path == staged or path.startswith(staged + "/"):
                relative = path[len(staged):].lstrip("/")
                path = (installed / relative).as_posix()
                break
        else:
            path = original_path
        rewritten.append(path + separator + suffix)
    return rewritten


def run_project_tests(project_root: Path, contract: dict, project_wheel: Path,
                      artifact_dir: Path, sandbox, *, tree="reference", profile=False,
                      modes=None, timeout=900, aggregate_profile=False):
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
    dependencies = without_project_wheel(
        locked_wheels(project_root, artifact_dir, group="execution"), project_wheel)
    wheels = [*dependencies, project_wheel]
    python, _installer = isolated_environment(scratch, wheels, sandbox, name="venv")
    site = python.parent.parent / "lib/python3.12/site-packages"
    test_root = scratch / "suite"
    test_root.mkdir()
    selected = _copy_suite(project_root / tree, test_root, contract)
    selected = _install_package_tests(selected, test_root, site, contract)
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
    import_mode = suite.get("import_mode", "importlib")
    arguments = ["-q", "--tb=short", "--show-capture=no", f"--import-mode={import_mode}", "--rootdir", str(test_root),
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
            "instrumentation": mode, "aggregate_profile": aggregate_profile, "progress_file": str(progress),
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
        if mode == "none" and (evidence.get("blocker") or {}).get("code") in {
                "pytest-fixture-missing", "pytest-plugin-import-failed"}:
            break
    oracle = reports["none"] if "none" in reports else reports[modes[0]]
    profiled = reports.get("cprofile") or {}
    traced = reports.get("tracemalloc") or {}
    merged = {**oracle, "runner": runner, "tests": suite.get("files", []), "python": str(python),
              "installed_site": str(site), "installer": "uv-0.9.5",
              "instrumentation_mode": "split" if len(reports) > 1 else next(iter(reports)),
              "instrumentation_modes": list(reports), "modes": reports,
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
