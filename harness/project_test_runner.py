"""Named suite runner for private project interpreters (standard library only)."""
from __future__ import annotations

import cProfile
import pstats
import tracemalloc
import resource
import platform
import doctest
import importlib
import importlib.util
import json
import re
from pathlib import Path
import sys
import sysconfig
import time
import traceback
import unittest

_HARNESS_ROOT = str(Path(__file__).resolve().parent.parent)
if _HARNESS_ROOT not in sys.path:
    sys.path.insert(0, _HARNESS_ROOT)
from harness.source_identity import (collect_profile_rows, combine_hotspots,
                                     profile_metadata, map_installed_path,
                                     sorted_frames)
from types import SimpleNamespace

_PATH_CACHE = {}


def _limit_test_memory(config):
    """Keep a broken candidate from exhausting the controller's Linux VM."""
    if platform.system() != "Linux":
        return None
    limit = config.get("memory_limit_bytes", 2 * 1024**3)
    if type(limit) is not int or limit < 64 * 1024**2:
        raise ValueError("test memory limit must be at least 64 MiB")
    _, hard = resource.getrlimit(resource.RLIMIT_AS)
    effective = limit if hard == resource.RLIM_INFINITY else min(limit, hard)
    resource.setrlimit(resource.RLIMIT_AS, (effective, effective))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    return effective


def _mapped(spec, value):
    key = value if isinstance(value, str) else str(value)
    if key not in _PATH_CACHE:
        _PATH_CACHE[key] = map_installed_path(spec, value)
    return _PATH_CACHE[key]


def _note_progress(config, test, phase):
    path = config.get("progress_file")
    if not path:
        return
    Path(path).write_text(json.dumps({"test": str(test)[:200], "phase": str(phase)[:40]}))


def _instrumentation(config):
    mode = config.get("instrumentation")
    if mode not in {None, "none", "cprofile", "tracemalloc"}:
        raise ValueError("unknown instrumentation mode")
    if mode:
        return mode
    return "cprofile" if config.get("profile") else "none"


def _stdlib_alias(module, paths):
    name = getattr(module, "__name__", "")
    if name.split(".")[0] not in sys.stdlib_module_names:
        return False
    if not paths:
        # Import machinery can replace an aliased builtin's spec with the
        # virtual alias spec, whose origin is None. Its canonical builtin
        # identity is checked by the caller instead.
        return name in sys.builtin_module_names or getattr(
            getattr(module, "__spec__", None), "origin", None) == "frozen"
    stdlib = Path(sysconfig.get_path("stdlib")).resolve()
    return all(Path(path).resolve().is_relative_to(stdlib) and
               not {"site-packages", "dist-packages"}.intersection(Path(path).resolve().relative_to(stdlib).parts)
               for path in paths)


def provenance(names, installed):
    checked = {}
    for name in names:
        importlib.import_module(name)
    for name, module in list(sys.modules.items()):
        if not any(name == prefix or name.startswith(prefix + ".") for prefix in names):
            continue
        paths = ([module.__file__] if getattr(module, "__file__", None) else []) + list(getattr(module, "__path__", []))
        if not paths and name not in names:
            # Virtual submodules (for example six.moves) have no source file.
            # Attribute them to their installed loader, never to a pathless
            # module merely because its name starts with the library name.
            loader = getattr(module, "__loader__", None)
            owner_name = type(loader).__module__
            owner = sys.modules.get(owner_name)
            origin = getattr(owner, "__file__", None)
            if (origin and any(owner_name == prefix or owner_name.startswith(prefix + ".")
                               for prefix in names)):
                paths = [origin]
        actual_name = getattr(module, "__name__", name)
        if not isinstance(module, type(sys)) and name not in names and _stdlib_alias(module, paths):
            # Some compatibility overlays copy stdlib module attributes into
            # a library-defined namespace rather than aliasing the module.
            owner_name = type(module).__module__
            owner = sys.modules.get(owner_name)
            origin = getattr(owner, "__file__", None)
            parent_name, _, child = name.rpartition(".")
            parent = sys.modules.get(parent_name)
            if (origin and Path(origin).resolve().is_relative_to(installed)
                    and any(owner_name == prefix or owner_name.startswith(prefix + ".") for prefix in names)
                    and parent is owner and vars(parent).get(child) is module):
                checked[name] = [str(origin)]
                continue
        if (name not in names and actual_name != name and sys.modules.get(actual_name) is module
                and _stdlib_alias(module, paths)
                and (not paths or any(not Path(p).resolve().is_relative_to(installed) for p in paths))):
            # An installed parent may explicitly re-export a canonical stdlib
            # module (zipp.compat.overlay.zipfile). Never accept arbitrary
            # external modules or a name that only resembles a library alias.
            parent_name, _, child = name.rpartition(".")
            parent = sys.modules.get(parent_name)
            origin = getattr(parent, "__file__", None)
            if (origin and Path(origin).resolve().is_relative_to(installed)
                    and vars(parent).get(child) is module):
                checked[name] = [str(origin)]
                continue
            # Virtual namespaces such as six.moves instead declare their
            # aliases through a meta importer owned by the installed library.
            for finder in sys.meta_path:
                owner_name = type(finder).__module__
                owner = sys.modules.get(owner_name)
                origin = getattr(owner, "__file__", None)
                if (not origin or not Path(origin).resolve().is_relative_to(installed)
                        or not any(owner_name == prefix or owner_name.startswith(prefix + ".")
                                   for prefix in names)):
                    continue
                find_spec = getattr(finder, "find_spec", None)
                spec = find_spec(name, None) if find_spec else None
                if spec is not None and spec.name == name and spec.loader is finder:
                    paths = [origin]
                    break
        if not paths or any(not Path(p).resolve().is_relative_to(installed) for p in paths):
            raise RuntimeError(f"installed-library provenance failed: {name}: {paths}")
        checked[name] = list(map(str, paths))
    return checked


def _spec_from_config(config):
    return SimpleNamespace(
        adapter={"modules": config.get("modules") or [],
                 "module_file": (config.get("source_files") or [None])[0],
                 "test_roots": config.get("test_roots") or []},
        import_root=config.get("import_root", "."),
        package=(config.get("modules") or [None])[0],
        tests=config.get("test_files") or [])


def _test_failure_record(report):
    """Return concise, structured failure evidence without test locals/captures."""
    phase = getattr(report, "when", None) or "collection"
    text = getattr(report, "longreprtext", None)
    if not text:
        text = str(getattr(report, "longrepr", "test collection failed"))
    record = {"node_id": str(getattr(report, "nodeid", "<unknown>"))[:500],
              "phase": phase, "summary": " ".join(str(text).split())[:1200]}
    if phase == "setup":
        fixture = re.search(r"(?m)^\s*(?:E\s+)?fixture ['\"]([\w.-]+)['\"] not found\s*$", text)
        if fixture:
            record["missing_fixture"] = fixture[1]
    return record


def _missing_fixture_blocker(failures):
    fixtures = sorted({row["missing_fixture"] for row in failures if "missing_fixture" in row})
    if not fixtures:
        return None
    return {"stage": "tests", "code": "pytest-fixture-missing",
            "reason": "pytest could not resolve fixtures: " + ", ".join(fixtures),
            "remedy": "restore the accepted test dependency profile or supply the upstream fixture files",
            "fixtures": fixtures}


def _enable_profiler():
    if sys.getprofile() is not None:
        return None
    profiler = cProfile.Profile()
    try:
        profiler.enable()
    except RuntimeError:
        return None
    return profiler


def _library_keep(installed, spec):
    """Package directories worth resolving. The rest of site-packages is not."""
    roots = []
    adapter = getattr(spec, "adapter", None) or {}
    module_file = adapter.get("module_file")
    if module_file:
        roots.append(Path(installed) / module_file)
    for module in adapter.get("modules") or []:
        if not module:
            continue
        base = Path(installed).joinpath(*str(module).split("."))
        roots.append(base)
        roots.append(Path(str(base) + ".py"))
    return roots


def _disable_profiler(profiler, installed, spec, root):
    profiler.disable()
    stats = pstats.Stats(profiler)
    keep = _library_keep(installed, spec)
    collected = collect_profile_rows(stats, root=installed, keep_under=keep or None)
    extra = collect_profile_rows(stats, root=root)
    rows = []
    seen = set()
    for row in [*collected["hotspots"], *extra["hotspots"]]:
        key = (row["path"], row["line"], row["function"])
        if key in seen:
            continue
        seen.add(key)
        rows.append(row)
    mapped = []
    for row in rows:
        path = Path(row["path"])
        source = row["path"]
        try:
            source = _mapped(spec, row["path"]) or row["path"]
            if path.is_absolute() and path.is_relative_to(root):
                source = path.relative_to(root).as_posix()
        except (OSError, ValueError, TypeError):
            source = row["path"]
        mapped.append({**row, "path": source})
    total = max(collected["profile_total_seconds"], extra["profile_total_seconds"])
    return {"hotspots": sorted_frames(mapped), "profile_total_seconds": total}


def _per_test_plugin(installed, spec, root, config):
    import pytest

    class PerTestPlugin:
        def __init__(self):
            self.installed = installed
            self.spec = spec
            self.root = root
            self.test_profiles = []
            self.conflicts = []
            self.order = []
            self.progress = config

        def _phase(self, item, phase):
            profiler = _enable_profiler()
            node_id = getattr(item, "nodeid", str(item))
            _note_progress(self.progress, node_id, phase)
            file_name = None
            path = getattr(item, "path", None) or getattr(item, "fspath", None)
            if path is not None:
                path = Path(str(path))
                try:
                    file_name = path.relative_to(self.root).as_posix()
                except ValueError:
                    file_name = path.name
            if profiler is None:
                self.conflicts.append({"code": "profiler_conflict", "node_id": node_id,
                                       "phase": phase, "file": file_name})
                yield
                return
            try:
                yield
            finally:
                payload = _disable_profiler(profiler, self.installed, self.spec, self.root)
                payload.update({"node_id": node_id, "phase": phase, "file": file_name})
                self.test_profiles.append(payload)
                if node_id not in self.order:
                    self.order.append(node_id)

        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_setup(self, item):
            yield from self._phase(item, "setup")

        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_call(self, item):
            yield from self._phase(item, "call")

        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_teardown(self, item):
            yield from self._phase(item, "teardown")

    return PerTestPlugin()


class _ProfilingResult(unittest.TextTestResult):
    def __init__(self, *args, installed=None, spec=None, root=None, sink=None, progress=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.installed = installed
        self.spec = spec
        self.root = root
        self.progress = progress or {}
        self.sink = sink if sink is not None else []
        self.conflicts = []
        self._profiler = None
        self._current = None

    def startTest(self, test):
        super().startTest(test)
        self._current = test.id()
        _note_progress(getattr(self, "progress", {}), self._current, "call")
        self._profiler = _enable_profiler()
        if self._profiler is None:
            self.conflicts.append({"code": "profiler_conflict", "node_id": self._current,
                                   "phase": "call"})

    def stopTest(self, test):
        if self._profiler is not None:
            payload = _disable_profiler(self._profiler, self.installed, self.spec, self.root)
            file_name = getattr(getattr(test, "__class__", None), "__module__", None)
            payload.update({"node_id": test.id(), "phase": "call", "file": file_name})
            self.sink.append(payload)
            self._profiler = None
        super().stopTest(test)


def main():
    request, output = map(Path, sys.argv[1:])
    config = json.loads(request.read_text())
    installed = Path(config["installed_site"]).resolve()
    root = Path(config["suite_root"]).resolve()
    spec = _spec_from_config(config)
    sys.path.insert(0, str(root))
    # Keep sibling helper imports working for suites whose conftest imports
    # test modules by their top-level filename (for example, test data shared
    # through ``from test_foo import ...``).
    test_dirs = set()
    for filename in config.get("files", []):
        path = (root / filename).resolve()
        if path.is_relative_to(root) and path.is_file():
            test_dirs.add(path.parent)
    for directory in sorted(test_dirs, key=lambda path: len(path.parts), reverse=True):
        sys.path.insert(0, str(directory))
    result = {"passed": False, "count": 0, "provenance": {}, "blocker": None,
              "test_profiles": [], "profiler_conflicts": []}
    result["memory_limit_bytes"] = _limit_test_memory(config)
    mode = _instrumentation(config)
    aggregate = mode == "cprofile" and config.get("aggregate_profile", False)
    result["instrumentation_mode"] = mode
    result.update(profile_metadata("suite", mode))
    import_profile = None
    profiler = None
    pytest_runner = config["runner"] == "pytest"
    if mode == "tracemalloc":
        tracemalloc.start()
    elif mode == "cprofile":
        profiler = _enable_profiler()
    try:
        if profiler is not None and not pytest_runner:
            result["provenance"] = provenance(config["modules"], installed)
            import_profile = _disable_profiler(profiler, installed, spec, root)
            profiler = None
        elif profiler is not None and pytest_runner and not aggregate:
            # Let pytest load installed plugins before importing the target
            # package. Some plugins register assertion rewriting for it.
            profiler.disable()
            profiler = None
        elif not pytest_runner:
            result["provenance"] = provenance(config["modules"], installed)
        if aggregate and profiler is None:
            profiler = _enable_profiler()
        runner = config["runner"]
        if runner == "pytest":
            import pytest
            class Evidence:
                count = 0
                executed = 0
                failures = []
                def pytest_collection_finish(self, session):
                    self.count = len(session.items)
                def pytest_runtest_logreport(self, report):
                    if report.when == "call" and not report.skipped:
                        self.executed += 1
                    if report.failed and (len(self.failures) < 30 or report.when == "setup"):
                        failure = _test_failure_record(report)
                        if "missing_fixture" in failure:
                            self.failures.append(failure)
                            pytest.exit(f"required fixture is unavailable: {failure['missing_fixture']}", returncode=1)
                        if len(self.failures) < 30:
                            self.failures.append(failure)
                def pytest_collectreport(self, report):
                    if report.failed and len(self.failures) < 30:
                        self.failures.append(_test_failure_record(report))
            class Progress:
                @pytest.hookimpl(hookwrapper=True)
                def pytest_runtest_setup(self, item):
                    _note_progress(config, item.nodeid, "setup")
                    yield
                @pytest.hookimpl(hookwrapper=True)
                def pytest_runtest_call(self, item):
                    _note_progress(config, item.nodeid, "call")
                    yield
                @pytest.hookimpl(hookwrapper=True)
                def pytest_runtest_teardown(self, item):
                    _note_progress(config, item.nodeid, "teardown")
                    yield
            evidence = Evidence()
            plugins = [evidence, Progress()]
            per_test = None
            if mode == "cprofile" and not aggregate:
                per_test = _per_test_plugin(installed, spec, root, config)
                plugins.append(per_test)
            status = pytest.main(config["arguments"], plugins=plugins)
            result.update(count=evidence.count, executed=evidence.executed, passed=status == 0 and evidence.executed > 0)
            result["failures"] = evidence.failures
            if per_test is not None:
                result["test_profiles"] = per_test.test_profiles
                result["profiler_conflicts"] = per_test.conflicts
                result["import_profile"] = import_profile
        elif runner == "unittest":
            suite = unittest.TestSuite()
            for index, filename in enumerate(config["files"]):
                _note_progress(config, filename, "call")
                path = Path(filename)
                relative = path.relative_to(root).with_suffix("")
                if all((root.joinpath(*relative.parts[:i]) / "__init__.py").is_file() for i in range(1, len(relative.parts))):
                    module = importlib.import_module(".".join(relative.parts))
                else:
                    spec_mod = importlib.util.spec_from_file_location(f"portlab_test_{index}", path)
                    module = importlib.util.module_from_spec(spec_mod)
                    sys.modules[spec_mod.name] = module
                    spec_mod.loader.exec_module(module)
                suite.addTests(unittest.defaultTestLoader.loadTestsFromModule(module))
            sink = []
            if mode == "cprofile" and not aggregate:
                def factory(*args, **kwargs):
                    return _ProfilingResult(*args, installed=installed, spec=spec, root=root,
                                            sink=sink, progress=config, **kwargs)
                runner_obj = unittest.TextTestRunner(verbosity=2, resultclass=factory)
            else:
                runner_obj = unittest.TextTestRunner(verbosity=2)
            outcome = runner_obj.run(suite)
            result.update(count=outcome.testsRun, executed=outcome.testsRun - len(outcome.skipped),
                          passed=outcome.wasSuccessful() and outcome.testsRun > len(outcome.skipped))
            result["test_profiles"] = sink
            result["profiler_conflicts"] = getattr(outcome, "conflicts", [])
            result["import_profile"] = import_profile
        else:
            failed, count = 0, 0
            doctest_profiles = []
            for index, filename in enumerate(config["files"]):
                _note_progress(config, filename, "call")
                file_profiler = _enable_profiler() if mode == "cprofile" and not aggregate else None
                if mode == "cprofile" and not aggregate and file_profiler is None:
                    result["profiler_conflicts"].append({"code": "profiler_conflict",
                                                         "file": filename, "phase": "doctest"})
                try:
                    if Path(filename).suffix == ".py":
                        spec_mod = importlib.util.spec_from_file_location(f"portlab_doctest_{index}", filename)
                        module = importlib.util.module_from_spec(spec_mod)
                        spec_mod.loader.exec_module(module)
                        outcome = doctest.testmod(module)
                    else:
                        outcome = doctest.testfile(filename, module_relative=False)
                finally:
                    if file_profiler is not None:
                        payload = _disable_profiler(file_profiler, installed, spec, root)
                        payload.update({"node_id": filename, "phase": "call",
                                        "file": str(Path(filename).relative_to(root)) if Path(filename).is_relative_to(root) else filename})
                        doctest_profiles.append(payload)
                failed += outcome.failed
                count += outcome.attempted
            result.update(count=count, passed=failed == 0 and count > 0)
            result["test_profiles"] = doctest_profiles
            result["import_profile"] = import_profile
        # For pytest, collect installed import provenance after plugin loading
        # and test collection so plugin assertion rewriting remains available.
        result["provenance"] = provenance(config["modules"], installed)
        if not result["passed"]:
            result["blocker"] = _missing_fixture_blocker(result.get("failures", [])) or {
                                 "stage": "tests", "code": "upstream-suite-failed",
                                 "reason": "the unchanged selected suite failed or executed no non-skipped tests",
                                 "remedy": "review recorded test output and required dependencies or services"}
        if not result["count"]:
            result["passed"] = False
            result["blocker"] = {"stage": "tests", "code": "empty-test-suite", "reason": "no tests executed",
                                 "remedy": "select the project's unchanged runnable suite"}
    except BaseException as error:
        traceback.print_exc()
        result["passed"] = False
        result["blocker"] = {"stage": "tests", "code": "test-execution-failed", "reason": str(error),
                             "remedy": "review suite dependencies, fixtures, and installed import provenance"}
        if pytest_runner and isinstance(error, ImportError):
            plugin = re.match(r'''Error importing plugin ["']([\w.-]+)["']:''', str(error))
            if plugin:
                result["blocker"] = {"stage": "tests", "code": "pytest-plugin-import-failed",
                    "reason": str(error), "plugin": plugin[1],
                    "remedy": "restore the accepted test profile, including the plugin and its dependencies"}
        if profiler is not None:
            profiler.disable()
    convert_started = time.perf_counter()
    if mode == "cprofile":
        ordered = [result.get("import_profile") or {"hotspots": []}]
        ordered.extend(result.get("test_profiles") or [])
        if aggregate and profiler is not None:
            ordered.append(_disable_profiler(profiler, installed, spec, root))
        rows = combine_hotspots(ordered)
        totals = [float((item or {}).get("profile_total_seconds") or 0) for item in ordered]
        result.update(hotspots=rows, allocation_sites=[], profile_total_seconds=sum(totals),
                      pytest_exit=0 if result["passed"] else 1)
        result.update(profile_metadata("suite", "cprofile"))
    elif mode == "tracemalloc":
        allocations = []
        current = peak = 0
        snapshot = None
        try:
            current, peak = tracemalloc.get_traced_memory()
            snapshot = tracemalloc.take_snapshot()
        except Exception:
            snapshot = None
        tracemalloc.stop()
        if snapshot is not None:
            for row in snapshot.statistics("lineno"):
                mapped = _mapped(spec, Path(row.traceback[0].filename).name)
                path = Path(row.traceback[0].filename)
                try:
                    if path.is_relative_to(installed):
                        mapped = _mapped(spec, path.relative_to(installed).as_posix())
                    elif path.is_relative_to(root):
                        mapped = path.relative_to(root).as_posix()
                except (OSError, ValueError):
                    pass
                if mapped:
                    allocations.append({"path": mapped, "line": row.traceback[0].lineno,
                                        "bytes": row.size, "blocks": row.count})
        rss = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        if platform.system() == "Linux":
            rss *= 1024
        result.update(hotspots=[], allocation_sites=allocations, current_python_bytes=current,
                      peak_python_bytes=peak, peak_rss_bytes=rss, pytest_exit=0 if result["passed"] else 1)
        result.update(profile_metadata("suite", "tracemalloc"))
    result["profile_conversion_seconds"] = time.perf_counter() - convert_started
    output.write_text(json.dumps(result))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
