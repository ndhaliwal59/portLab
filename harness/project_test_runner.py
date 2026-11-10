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
from pathlib import Path
import sys
import traceback
import unittest


def provenance(names, installed):
    checked = {}
    for name in names:
        importlib.import_module(name)
    for name, module in list(sys.modules.items()):
        if not any(name == prefix or name.startswith(prefix + ".") for prefix in names):
            continue
        paths = ([module.__file__] if getattr(module, "__file__", None) else []) + list(getattr(module, "__path__", []))
        if not paths or any(not Path(p).resolve().is_relative_to(installed) for p in paths):
            raise RuntimeError(f"installed-library provenance failed: {name}: {paths}")
        checked[name] = list(map(str, paths))
    return checked


def main():
    request, output = map(Path, sys.argv[1:])
    config = json.loads(request.read_text())
    installed = Path(config["installed_site"]).resolve()
    root = Path(config["suite_root"]).resolve()
    # Only staged helpers, never the original source checkout.
    sys.path.insert(0, str(root))
    result = {"passed": False, "count": 0, "provenance": {}, "blocker": None}
    profiler = cProfile.Profile()
    if config.get("profile"):
        tracemalloc.start()
        profiler.enable()
    try:
        result["provenance"] = provenance(config["modules"], installed)
        runner = config["runner"]
        if runner == "pytest":
            import pytest
            class Evidence:
                count = 0
                executed = 0
                def pytest_collection_finish(self, session):
                    self.count = len(session.items)
                def pytest_runtest_logreport(self, report):
                    if report.when == "call" and not report.skipped:
                        self.executed += 1
            evidence = Evidence()
            status = pytest.main(config["arguments"], plugins=[evidence])
            result.update(count=evidence.count, executed=evidence.executed, passed=status == 0 and evidence.executed > 0)
        elif runner == "unittest":
            suite = unittest.TestSuite()
            for index, filename in enumerate(config["files"]):
                path = Path(filename)
                # Preserve relative imports for tests inside a staged package.
                relative = path.relative_to(root).with_suffix("")
                if all((root.joinpath(*relative.parts[:i]) / "__init__.py").is_file() for i in range(1, len(relative.parts))):
                    module = importlib.import_module(".".join(relative.parts))
                else:
                    spec = importlib.util.spec_from_file_location(f"portlab_test_{index}", path)
                    module = importlib.util.module_from_spec(spec)
                    sys.modules[spec.name] = module
                    spec.loader.exec_module(module)
                suite.addTests(unittest.defaultTestLoader.loadTestsFromModule(module))
            outcome = unittest.TextTestRunner(verbosity=2).run(suite)
            result.update(count=outcome.testsRun, passed=outcome.wasSuccessful() and outcome.testsRun > len(outcome.skipped))
        else:
            failed, count = 0, 0
            for index, filename in enumerate(config["files"]):
                if Path(filename).suffix == ".py":
                    spec = importlib.util.spec_from_file_location(f"portlab_doctest_{index}", filename)
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    outcome = doctest.testmod(module)
                else:
                    outcome = doctest.testfile(filename, module_relative=False)
                failed += outcome.failed
                count += outcome.attempted
            result.update(count=count, passed=failed == 0 and count > 0)
        result["provenance"] = provenance(config["modules"], installed)
        if not result["passed"]:
            result["blocker"] = {"stage": "tests", "code": "upstream-suite-failed",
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
    if config.get("profile"):
        profiler.disable()
        current, peak = tracemalloc.get_traced_memory()
        def source_path(filename):
            path = Path(filename)
            if path.is_relative_to(installed):
                relative = path.relative_to(installed)
                if any(relative.parts[0] == name.split(".")[0] or relative.name == name + ".py" for name in config["modules"]):
                    sources = config.get("source_files", [])
                    return sources[0] if sources and relative.name == Path(sources[0]).name else (Path(config.get("import_root", ".")) / relative).as_posix()
            if path.is_relative_to(root):
                return path.relative_to(root).as_posix()
            return None
        rows = []
        for (filename, line, name), (_, calls, own, cumulative, _) in pstats.Stats(profiler).stats.items():
            mapped = source_path(filename)
            if mapped:
                rows.append({"path": mapped, "line": line, "function": name, "calls": calls,
                             "self_seconds": own, "cumulative_seconds": cumulative})
        allocations = []
        for row in tracemalloc.take_snapshot().statistics("lineno"):
            mapped = source_path(row.traceback[0].filename)
            if mapped:
                allocations.append({"path": mapped, "line": row.traceback[0].lineno, "bytes": row.size, "blocks": row.count})
        rss = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        if platform.system() == "Linux":
            rss *= 1024
        result.update(hotspots=rows, allocation_sites=allocations, current_python_bytes=current,
                      peak_python_bytes=peak, peak_rss_bytes=rss, pytest_exit=0 if result["passed"] else 1)
    output.write_text(json.dumps(result))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
