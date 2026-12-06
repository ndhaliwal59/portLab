"""Declarative discovery and offline preparation regressions."""

import base64
import csv
import hashlib
import io
import json
import platform
from pathlib import Path
import shutil
import platform
import sysconfig
import subprocess
import sys
import zipfile

import pytest

from harness import project_adapter, project_build
from harness.project_adapter import infer_adapter, project_contract
from harness.project_build import BuildBlocker, locked_wheels
from harness.project_discovery import DiscoveryError, dependency_groups, requirements_file
from harness.projects import (prepare_project, configure_project, load_project, resolve_project_environment,
                              approve_project_guide, _hash_tree)
from harness.runtime import ROOT
from harness.config import load_config
from harness.project_checks import baseline_project


def source_tree(root):
    source = root / "source"
    (source / "demo").mkdir(parents=True)
    (source / "demo/__init__.py").write_text("def value(x): return x + 1\n")
    (source / "tests").mkdir()
    (source / "tests/test_demo.py").write_text("import demo\ndef test_value(): assert demo.value(1) == 2\n")
    (source / "pyproject.toml").write_text('[project]\nname="demo"\nversion="1.2.3"\n')
    return source


def test_project_test_failure_feedback_is_bounded(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from harness import project_tests

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    site_python = scratch / "venv/bin/python"
    monkeypatch.setattr(project_tests, "locked_wheels", lambda *args, **kwargs: [])
    monkeypatch.setattr(project_tests, "isolated_environment", lambda *args, **kwargs: (site_python, "pip-test"))
    monkeypatch.setattr(project_tests, "_copy_suite", lambda *args, **kwargs: [str(tmp_path / "suite/test_demo.py")])

    class Sandbox:
        def __init__(self):
            self.scratch = scratch
            self.call = None

        def run(self, argv, **kwargs):
            self.call = (argv, kwargs)
            assert kwargs["timeout"] == 30
            request = json.loads(Path(argv[-2]).read_text())
            output = Path(argv[-1])
            failures = [{"node_id": "tests/test_demo.py::test_value", "phase": "call",
                         "summary": "AssertionError: expected 2"}]
            output.write_text(json.dumps({"passed": False, "count": 1, "executed": 1,
                                          "failures": failures,
                                          "blocker": {"stage": "tests", "code": "failure"}}))
            assert "--tb=short" in request["arguments"]
            assert "--show-capture=no" in request["arguments"]
            return SimpleNamespace(returncode=1, timed_out=False, output="short test failure", seconds=0.1)

    sandbox = Sandbox()
    result = project_tests.run_project_tests(tmp_path, {
        "tests": {"runner": "pytest", "files": ["tests/test_demo.py"], "roots": []},
        "imports": {"modules": ["demo"], "root": "."}},
        tmp_path / "demo-1.0-py3-none-any.whl", tmp_path / "artifacts", sandbox, timeout=30)

    assert result["returncode"] == 1
    assert result["failures"] == [{"node_id": "tests/test_demo.py::test_value", "phase": "call",
                                   "summary": "AssertionError: expected 2"}]
    assert result["environment_setup_seconds"] >= 0
    assert result["test_process_seconds"] >= 0
    assert sandbox.call[1]["output_limit"] == 16_000


@pytest.mark.parametrize("loader_location", ["installed", "outside", "missing"])
def test_virtual_submodule_provenance_requires_installed_library_loader(tmp_path, monkeypatch, loader_location):
    import types
    from harness.project_test_runner import provenance

    installed = tmp_path / "site"
    installed.mkdir()
    library = types.ModuleType("portlab_virtual_test")
    library.__file__ = str(installed / "portlab_virtual_test.py")
    owner = types.ModuleType("portlab_virtual_test.loader")
    if loader_location != "missing":
        owner.__file__ = str((installed if loader_location == "installed" else tmp_path) / "loader.py")
    loader_type = type("Loader", (), {"__module__": owner.__name__})
    child = types.ModuleType("portlab_virtual_test.moves")
    child.__loader__ = loader_type()
    for module in (library, owner, child):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    # A loader helper is part of the library and must also pass provenance.
    if loader_location == "installed":
        assert provenance([library.__name__], installed)[child.__name__] == [owner.__file__]
    else:
        with pytest.raises(RuntimeError, match="provenance failed"):
            provenance([library.__name__], installed)


def test_virtual_loader_does_not_allow_file_backed_shadow_module(tmp_path, monkeypatch):
    import types
    from harness.project_test_runner import provenance

    library = types.ModuleType("portlab_shadow_test")
    library.__file__ = str(tmp_path / "site/library.py")
    loader_type = type("Loader", (), {"__module__": library.__name__})
    child = types.ModuleType("portlab_shadow_test.moves")
    child.__file__ = str(tmp_path / "shadow.py")
    child.__loader__ = loader_type()
    monkeypatch.setitem(sys.modules, library.__name__, library)
    monkeypatch.setitem(sys.modules, child.__name__, child)
    with pytest.raises(RuntimeError, match="provenance failed"):
        provenance([library.__name__], tmp_path / "site")


@pytest.mark.parametrize(("claims_alias", "target"), [(True, "builtins"), (True, "json"),
                                                        (False, "builtins"), (True, "shadow")])
def test_import_alias_provenance_requires_installed_finder(tmp_path, monkeypatch, claims_alias, target):
    import importlib.machinery
    import types
    from harness.project_test_runner import provenance

    library = types.ModuleType("portlab_alias_test")
    library.__file__ = str(tmp_path / "site/library.py")
    alias = "portlab_alias_test.moves.builtins"

    class Finder:
        __module__ = library.__name__

        def find_spec(self, fullname, path=None):
            if claims_alias and fullname == alias:
                return importlib.machinery.ModuleSpec(fullname, self)

    monkeypatch.setattr(sys, "meta_path", [*sys.meta_path, Finder()])
    monkeypatch.setitem(sys.modules, library.__name__, library)
    shadow = types.ModuleType("portlab_alias_shadow")
    shadow.__file__ = str(tmp_path / "shadow.py")
    monkeypatch.setitem(sys.modules, shadow.__name__, shadow)
    monkeypatch.setitem(sys.modules, alias, shadow if target == "shadow" else sys.modules[target])
    if target == "builtins":
        monkeypatch.setattr(sys.modules[target], "__spec__", importlib.machinery.ModuleSpec(alias, Finder()))
    if claims_alias and target != "shadow":
        assert provenance([library.__name__], tmp_path / "site")[alias] == [library.__file__]
    else:
        with pytest.raises(RuntimeError, match="provenance failed"):
            provenance([library.__name__], tmp_path / "site")


@pytest.mark.parametrize("parent_owned", [True, False])
def test_explicit_stdlib_reexport_requires_installed_parent(tmp_path, monkeypatch, parent_owned):
    import types
    from harness.project_test_runner import provenance
    library = types.ModuleType("portlab_reexport_test")
    library.__file__ = str(tmp_path / "site/library.py")
    parent = types.ModuleType("portlab_reexport_test.overlay")
    parent.__file__ = str(tmp_path / ("site/overlay.py" if parent_owned else "shadow.py"))
    parent.json = sys.modules["json"]
    for name, module in [(library.__name__, library), (parent.__name__, parent),
                         (parent.__name__ + ".json", parent.json)]:
        monkeypatch.setitem(sys.modules, name, module)
    if parent_owned:
        assert provenance([library.__name__], tmp_path / "site")[parent.__name__ + ".json"] == [parent.__file__]
    else:
        with pytest.raises(RuntimeError, match="provenance failed"):
            provenance([library.__name__], tmp_path / "site")


@pytest.mark.parametrize("phase", ["setup", "call", "teardown", "collection"])
def test_pytest_failure_record_identifies_node_phase_and_bounds_summary(phase):
    from types import SimpleNamespace
    from harness.project_test_runner import _test_failure_record

    report = SimpleNamespace(nodeid="tests/test_parser.py::test_case", when=None if phase == "collection" else phase,
                             longreprtext="AssertionError: expected token " + "x" * 5000)
    record = _test_failure_record(report)

    assert record["node_id"] == "tests/test_parser.py::test_case"
    assert record["phase"] == phase
    assert len(record["summary"]) <= 1200
    assert record["summary"].startswith("AssertionError")


@pytest.mark.parametrize(("plugin", "expected"), [
    (None, {"code": "pytest-fixture-missing", "fixtures": ["missing_fixture"]}),
    ("portlab_missing_test_plugin", {"code": "pytest-plugin-import-failed", "plugin": "portlab_missing_test_plugin"}),
])
def test_pytest_reports_missing_test_dependencies(tmp_path, plugin, expected):
    test_file = tmp_path / "test_dependencies.py"
    test_file.write_text("def test_requires_fixture(missing_fixture):\n    pass\n\n"
                         "def test_stops_after_missing_fixture():\n    assert False\n")
    request, output = tmp_path / "request.json", tmp_path / "result.json"
    arguments = [str(test_file)] + (["-p", plugin] if plugin else [])
    request.write_text(json.dumps({"runner": "pytest", "suite_root": str(tmp_path),
                                   "installed_site": str(tmp_path), "modules": [], "arguments": arguments}))
    process = subprocess.run([sys.executable, "-I", str(ROOT / "harness/project_test_runner.py"), str(request), str(output)],
                             capture_output=True, text=True, timeout=30)
    assert process.returncode == 1, process.stderr
    result = json.loads(output.read_text())
    assert {key: result["blocker"][key] for key in expected} == expected
    assert result.get("executed", 0) == 0


def test_exported_profile_pins_accepted_test_wheels(tmp_path):
    from harness.projects import export_test_profile

    source = source_tree(tmp_path)
    spec = prepare_project(str(source), root=tmp_path / "controller")
    project = spec.metadata()
    pytest_wheel = "pytest-8.4.2-py3-none-any.whl"
    project["environment_lock"] = {"schema_version": 2, "sha256": "lock", "execution": {"artifacts": [
        {"name": "pytest", "version": "8.4.2", "filename": pytest_wheel, "sha256": "1" * 64}]}}
    collected = tmp_path / "collected"
    collected.mkdir()
    (collected / "project.json").write_text(json.dumps(project))
    report = collected / "report.json"
    report.write_text(json.dumps({"state": "accepted", "project": project}))
    adapter = tmp_path / "adapter.json"
    adapter.write_text(json.dumps(export_test_profile(collected)))
    replay = prepare_project(str(source), adapter=adapter, root=tmp_path / "replay")
    assert replay.contract["tests"] == spec.contract["tests"]
    assert replay.contract["dependencies"]["test"] == ["pytest==8.4.2"]
    assert replay.contract["dependencies"]["execution_wheel_hashes"] == {pytest_wheel: "1" * 64}
    report.write_text(json.dumps({"state": "blocked", "project": project}))
    with pytest.raises(ValueError, match="collected accepted run"):
        export_test_profile(collected)


def test_resolver_rejects_changed_wheel_from_an_accepted_profile(tmp_path, monkeypatch):
    from types import SimpleNamespace

    spec = prepare_project(str(source_tree(tmp_path)), root=tmp_path / "controller")
    artifact = "pytest-8.4.2-py3-none-any.whl"
    spec.contract["dependencies"]["execution_wheel_hashes"] = {artifact: "1" * 64}
    monkeypatch.setattr("harness.sandbox.sandbox_for", lambda *args: SimpleNamespace(preflight=lambda: None))
    monkeypatch.setattr(project_build, "isolated_environment", lambda *args, **kwargs: (None, None))
    monkeypatch.setattr(project_build, "_hook", lambda *args: [] if args[-1] == "requirements" else
                        {"metadata": "Name: demo\nVersion: 1.2.3\n"})
    def download(project, requirements, constraints, destination, installer):
        destination.mkdir()
        return {"artifacts": [{"filename": artifact, "sha256": "2" * 64}] if destination.name == "execution" else []}
    monkeypatch.setattr(project_build, "_download_group", download)
    destination = tmp_path / "artifacts"
    with pytest.raises(BuildBlocker, match="accepted-test-lock-mismatch") as error:
        project_build.resolve_project_artifacts(Path(spec.root), spec.contract, destination)
    assert error.value.blocker["evidence"]["changed"] == [artifact]
    assert list(destination.iterdir()) == []


def wheel(directory, name, version, entries, *, requires=(), entrypoints=None):
    directory.mkdir(parents=True, exist_ok=True)
    dist = name.replace("-", "_")
    info = f"{dist}-{version}.dist-info"
    files = dict(entries)
    files[f"{info}/METADATA"] = (f"Metadata-Version: 2.2\nName: {name}\nVersion: {version}\n" +
        "".join(f"Requires-Dist: {item}\n" for item in requires) + "\n").encode()
    files[f"{info}/WHEEL"] = b"Wheel-Version: 1.0\nGenerator: PortLab-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    if entrypoints:
        files[f"{info}/entry_points.txt"] = entrypoints.encode()
    rows = []
    for filename, data in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
        rows.append([filename, "sha256=" + digest, str(len(data))])
    record = f"{info}/RECORD"
    out = io.StringIO()
    csv.writer(out).writerows([*rows, [record, "", ""]])
    files[record] = out.getvalue().encode()
    target = directory / f"{dist}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(target, "w") as archive:
        for filename, data in files.items():
            archive.writestr(filename, data)
    return target


def test_requirements_includes_constraints_and_path_boundaries(tmp_path):
    (tmp_path / "req").mkdir()
    (tmp_path / "req/test.txt").write_text('-r common.txt\n-c pins.txt\npytest>=8 # runner\n')
    (tmp_path / "req/common.txt").write_text('-r ../base.txt\n')
    (tmp_path / "base.txt").write_text('hypothesis; python_version >= "3.12"\n')
    (tmp_path / "req/pins.txt").write_text('pytest<10\n')
    deps, constraints = requirements_file(tmp_path, "req/test.txt")
    assert deps == ['hypothesis; python_version >= "3.12"', "pytest>=8"]
    assert constraints == ["pytest<10"]
    (tmp_path / "req/common.txt").write_text('-r test.txt\n')
    with pytest.raises(DiscoveryError, match="requirements-cycle"):
        requirements_file(tmp_path, "req/test.txt")
    for text in ('-r ../../escape.txt', '--index-url https://example.org', '-e .', 'foo @ https://example.org/foo.whl'):
        (tmp_path / "req/test.txt").write_text(text)
        with pytest.raises(DiscoveryError):
            requirements_file(tmp_path, "req/test.txt")


def test_groups_expand_without_dropping_constraints():
    assert dependency_groups({"base": ["foo>=1"], "tests": [{"include-group": "base"}, "foo<2"]})["tests"] == ["foo>=1", "foo<2"]
    for groups in ({"a": [{"include-group": "a"}]}, {"a": [{"include-group": "missing"}]}, {"test_a": [], "test-a": []}):
        with pytest.raises(DiscoveryError):
            dependency_groups(groups)


@pytest.mark.parametrize("declaration", [
    '[tool.setuptools.package-dir]\n""="lib"\n[tool.setuptools]\npackages=["demo"]\n',
    '[tool.uv.build-backend]\nmodule-root="lib"\nmodule-name="demo"\n',
    '[tool.hatch.build.targets.wheel]\npackages=["lib/demo"]\n',
    '[[tool.poetry.packages]]\ninclude="demo"\nfrom="lib"\n',
    '[tool.pdm.build]\npackage-dir="lib"\n',
    '[tool.setuptools.packages.find]\nwhere=["lib"]\n',
])
def test_explicit_layout_beats_distribution_guess(tmp_path, declaration):
    source = source_tree(tmp_path)
    (source / "lib").mkdir()
    shutil.move(source / "demo", source / "lib/demo")
    (source / "pyproject.toml").write_text('[project]\nname="unrelated-dist"\nversion="1"\n' + declaration)
    spec = prepare_project(str(source), root=tmp_path / "controller")
    assert spec.adapter["import_root"] == "lib"
    assert spec.adapter["modules"] == ["demo"]


def test_subdirectory_and_partial_override_survive_configuration(tmp_path):
    parent = tmp_path / "repo"
    parent.mkdir()
    source = source_tree(parent)
    (source / "qa").mkdir()
    (source / "qa/test_other.py").write_text("def test_other(): pass\n")
    override = tmp_path / "override.json"
    override.write_text(json.dumps({"contract": {"tests": {"files": ["source/qa/test_other.py"], "roots": ["source/qa"]}}}))
    spec = prepare_project(str(parent), root=tmp_path / "controller", subdirectory="source", adapter=override)
    assert spec.contract["source"]["subdirectory"] == "source"
    assert spec.adapter["import_root"] == "source"
    upgraded = configure_project(spec.id, root=tmp_path / "controller")
    assert upgraded.tests == ["source/qa/test_other.py"]
    assert load_project(spec.id, tmp_path / "controller").configuration_hash == upgraded.configuration_hash


def test_partial_import_mapping_and_project_subdirectory_override(tmp_path):
    parent = tmp_path / "repo"
    parent.mkdir()
    source = source_tree(parent)
    (parent / "pyproject.toml").write_text('[project]\nname="workspace"\nversion="99"\n')
    (source / "lib").mkdir()
    shutil.move(source / "demo", source / "lib/demo")
    override = tmp_path / "override.json"
    override.write_text(json.dumps({"contract": {"source": {"subdirectory": "source"}, "imports": {"root": "source/lib"}}}))
    spec = prepare_project(str(parent), root=tmp_path / "controller", adapter=override)
    assert spec.name == "demo" and spec.version == "1.2.3"
    assert spec.adapter["import_root"] == "source/lib"
    assert configure_project(spec.id, root=tmp_path / "controller").adapter == spec.adapter


def test_profiles_are_not_combined_and_explicit_selection_persists(tmp_path):
    source = source_tree(tmp_path)
    with (source / "pyproject.toml").open("a") as f:
        f.write('[dependency-groups]\nbase=["attrs<25"]\ntest=[{include-group="base"},"pytest>=8"]\ndev=["hypothesis"]\n')
    spec = prepare_project(str(source), root=tmp_path / "controller")
    assert spec.contract["dependencies"]["selection_required"]
    selected = configure_project(spec.id, root=tmp_path / "controller", test_profile="dependency-groups:test")
    assert selected.contract["dependencies"]["test"] == ["attrs<25", "pytest>=8"]
    repeated = configure_project(spec.id, root=tmp_path / "controller")
    assert repeated.contract["dependencies"]["selected_test_profile"] == "dependency-groups:test"


def test_unrelated_optional_features_do_not_force_test_selection(tmp_path):
    source = source_tree(tmp_path)
    with (source / "pyproject.toml").open("a") as f:
        f.write('[project.optional-dependencies]\nfeature=["attrs"]\nremote=["foo @ https://example.org/foo.whl"]\n')
    spec = prepare_project(str(source), root=tmp_path / "controller")
    assert not spec.contract["dependencies"]["selection_required"]
    assert "optional-dependencies:remote" in spec.contract["discovery"]["unsupported_profiles"]


def test_optional_all_extra_with_pytest_selects_complete_test_dependencies(tmp_path):
    source = source_tree(tmp_path)
    with (source / "pyproject.toml").open("a") as f:
        f.write('[project.optional-dependencies]\nall=["ruff>=0.16", "pytest>=8", "hypothesis>=6"]\nfeature=["attrs"]\n')
    spec = prepare_project(str(source), root=tmp_path / "controller")
    dependencies = spec.contract["dependencies"]
    assert dependencies["selected_test_profile"] == "optional-dependencies:all"
    assert dependencies["test"] == ["ruff>=0.16", "pytest>=8", "hypothesis>=6"]
    assert not dependencies["selection_required"]


def test_poetry_and_setuptools_test_dependencies(tmp_path):
    source = source_tree(tmp_path)
    with (source / "pyproject.toml").open("a") as f:
        f.write('[tool.poetry.group.test.dependencies]\npytest="^8.2"\nhypothesis={version="~6.1",extras=["cli"]}\n')
    spec = prepare_project(str(source), root=tmp_path / "controller")
    assert spec.contract["dependencies"]["test"] == ["pytest>=8.2,<9", "hypothesis[cli]>=6.1,<6.2"]
    (source / "pyproject.toml").unlink()
    (source / "setup.cfg").write_text('[metadata]\nname=demo\nversion=1.2.3\n[options.extras_require]\ntest=\n pytest<9\n')
    contract = project_contract(source, "demo", "1.2.3", infer_adapter(source, "demo", "1.2.3"))
    assert contract["dependencies"]["selected_test_profile"] == "setuptools-extra:test"
    assert contract["dependencies"]["test"] == ["pytest<9"]


def test_literal_setup_py_extras_are_available_without_executing_setup(tmp_path):
    source = source_tree(tmp_path)
    (source / "pyproject.toml").unlink()
    (source / "setup.py").write_text(
        "from setuptools import setup\n"
        "setup(name='demo', extras_require={'extras': ['arrow>=1', 'pytest']})\n")
    contract = project_contract(source, "demo", "1.2.3",
        infer_adapter(source, "demo", "1.2.3"), test_profile="setuptools-extra:extras")
    assert contract["dependencies"]["selected_test_profile"] == "setuptools-extra:extras"
    assert contract["dependencies"]["test"] == ["arrow>=1", "pytest"]


def test_construct_adapter_freezes_complete_upstream_test_dependencies(tmp_path):
    source = source_tree(tmp_path)
    adapter = Path(__file__).parent / "fixtures/construct/adapter.json"
    spec = prepare_project(str(source), adapter=adapter, test_profile="portlab:construct-tests",
                          root=tmp_path / "controller")
    assert spec.contract["dependencies"]["selected_test_profile"] == "portlab:construct-tests"
    assert spec.contract["dependencies"]["test"] == [
        "pytest-benchmark", "numpy", "arrow", "ruamel.yaml", "cloudpickle", "lz4", "cryptography"]


def test_literal_tox_profiles_and_unsupported_setup(tmp_path):
    source = source_tree(tmp_path)
    (source / "tox.ini").write_text('[testenv]\ndeps=pytest>=8\ncommands=python -m pytest {posargs:tests}\n[testenv:py312]\n[testenv:py311]\n')
    contract = project_contract(source, "demo", "1.2.3", infer_adapter(source, "demo", "1.2.3"))
    assert contract["dependencies"]["selected_test_profile"] == "tox:testenv:py312"
    assert contract["tests"]["files"] == ["tests/test_demo.py"]
    with (source / "tox.ini").open("a") as f:
        f.write('commands_pre=sh setup.sh\n')
    # py311 is excluded, not silently substituted for the selected CPython.
    assert contract["tests"]["runner"] == "pytest"


def test_tox_test_suite_is_not_ambiguous_with_docs_and_style(tmp_path):
    source = source_tree(tmp_path)
    (source / "tox.ini").write_text(
        "[testenv]\ndeps=pytest\ncommands=pytest {posargs:tests}\n"
        "[testenv:docs]\ncommands=sphinx-build docs build\n"
        "[testenv:style]\ncommands=pre-commit run --all-files\n")
    contract = project_contract(source, "demo", "1.2.3", infer_adapter(source, "demo", "1.2.3"))
    assert contract["dependencies"]["selected_test_profile"] == "tox:testenv"
    assert contract["dependencies"]["selection_required"] is False
    assert contract["tests"]["runner"] == "pytest"
    assert contract["tests"]["files"] == ["tests/test_demo.py"]
    assert contract["discovery"]["tox"]["tox:testenv:docs"]["unsupported"]


def test_pytest_import_mode_accepts_only_named_modes(tmp_path):
    source = source_tree(tmp_path)
    adapter = infer_adapter(source, "demo", "1.2.3")
    contract = project_contract(source, "demo", "1.2.3", adapter,
                                override={"tests": {"import_mode": "prepend"}})
    assert contract["tests"]["import_mode"] == "prepend"
    with pytest.raises(ValueError, match="tests.import_mode"):
        project_contract(source, "demo", "1.2.3", adapter,
                         override={"tests": {"import_mode": "--rootdir=/"}})


def test_setup_py_unittest_discover_selects_in_package_tests(tmp_path):
    source = tmp_path / "pure"
    package = source / "curve"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("def value():\n    return 1\n")
    (package / "test_curve.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_value(self):\n        pass\n")
    (package / "speed_curve.py").write_text("def run():\n    pass\n")
    (source / "setup.py").write_text(
        "import unittest\n"
        "from distutils.core import setup\n"
        "def run():\n"
        "    unittest.defaultTestLoader.discover(\"curve\")\n"
        "    unittest.defaultTestLoader.loadTestsFromName(\"curve.kat\")\n"
        "setup(name=\"curve\", packages=[\"curve\"])\n")
    adapter = infer_adapter(source, "curve", "0.0.1")
    contract = project_contract(source, "curve", "0.0.1", adapter)
    assert contract["tests"]["runner"] == "unittest"
    assert contract["tests"]["profile"] == "setup.py:test"
    assert contract["tests"]["files"] == ["curve/test_curve.py"]
    assert contract["tests"]["roots"] == []
    from harness.project_tests import _copy_suite
    staged = _copy_suite(source, tmp_path / "suite", contract)
    assert staged == [str(tmp_path / "suite/_portlab_upstream_tests/curve/test_curve.py")]
    assert not (tmp_path / "suite/curve").exists()
    ambiguous = tmp_path / "ambiguous"
    shutil.copytree(source, ambiguous)
    (ambiguous / "other").mkdir()
    (ambiguous / "setup.py").write_text(
        "import unittest\n"
        "unittest.defaultTestLoader.discover(\"curve\")\n"
        "unittest.defaultTestLoader.discover(\"other\")\n")
    other = infer_adapter(ambiguous, "curve", "0.0.1")
    assert project_contract(ambiguous, "curve", "0.0.1", other)["tests"]["files"] == []


def test_in_package_tests_keep_the_installed_package_context(tmp_path):
    from harness.project_tests import _copy_suite, _install_package_tests

    source = tmp_path / "source"
    tests = source / "h11/tests"
    tests.mkdir(parents=True)
    (tests / "__init__.py").write_text("")
    (tests / "test_events.py").write_text("from .._events import Request\n")
    (source / "h11/__init__.py").write_text("")
    (source / "h11/_events.py").write_text("class Request: pass\n")
    contract = {
        "imports": {"modules": ["h11"]},
        "tests": {"files": ["h11/tests/test_events.py"], "roots": ["h11/tests"]},
    }
    suite_root = tmp_path / "suite"
    suite_root.mkdir()
    staged = _copy_suite(source, suite_root, contract)
    site = tmp_path / "site-packages"
    installed_package = site / "h11"
    installed_package.mkdir(parents=True)
    (installed_package / "__init__.py").write_text("")
    selected = _install_package_tests(staged, suite_root, site, contract)

    assert selected == [str(installed_package / "tests/test_events.py")]
    assert (installed_package / "tests/test_events.py").read_text().startswith("from .._events")


def _package_suite(root, name="parsimonious"):
    source = root / name
    package = source / name
    tests = package / "tests"
    tests.mkdir(parents=True)
    (package / "__init__.py").write_text("def value():\n    return 1\n")
    (tests / "__init__.py").write_text("")
    (tests / "test_grammar.py").write_text("def test_value():\n    pass\n")
    (tests / "benchmarks.py").write_text("def test_not_collected():\n    pass\n")
    (source / "pyproject.toml").write_text(
        '[project]\nname="parsimonious"\nversion="0.11.0"\n'
        '[project.optional-dependencies]\ntesting=["pytest"]\n')
    return source


def test_host_timing_probes_stay_out_of_the_correctness_suite(tmp_path):
    source = _package_suite(tmp_path)
    probe = source / "parsimonious" / "tests" / "test_benchmarks.py"
    probe.write_text(
        "import unittest\n"
        "from functools import partial\n"
        "from timeit import timeit\n"
        "timeit = partial(timeit, number=500000)\n"
        "class TestBenchmarks(unittest.TestCase):\n"
        "    def test_call_vs_inline(self):\n"
        "        no_call = timeit('l[0] += 1', 'l = [0]')\n"
        "        call = timeit('add(); l[0] += 1', 'l = [0]\\n'"
        "                      'def add():\\n'"
        "                      '    pass')\n"
        "        self.assertTrue(no_call < call, '%s (no call) < %s (call)' % (no_call, call))\n")
    library_timing = source / "parsimonious" / "tests" / "test_library_timing.py"
    library_timing.write_text(
        "from timeit import timeit\n"
        "def test_parse_timing():\n"
        "    plain = timeit('parse(text)', 'from parsimonious import parse\\ntext = \"ab\"')\n"
        "    wrapped = timeit('Grammar(text)', 'from parsimonious import Grammar\\ntext = \"ab\"')\n"
        "    assert plain < wrapped\n")
    (source / "tox.ini").write_text(
        "[testenv]\ndeps = pytest\ncommands = pytest parsimonious\n")
    contract = project_contract(source, "parsimonious", "0.11.0",
                                infer_adapter(source, "parsimonious", "0.11.0"))
    assert contract["tests"]["files"] == [
        "parsimonious/tests/test_grammar.py",
        "parsimonious/tests/test_library_timing.py",
    ]
    assert contract["tests"]["host_timing_probes"] == ["parsimonious/tests/test_benchmarks.py"]
    forced = project_contract(source, "parsimonious", "0.11.0",
                              infer_adapter(source, "parsimonious", "0.11.0"),
                              override={"tests": {"files": ["parsimonious/tests/test_benchmarks.py"]}})
    assert forced["tests"]["files"] == ["parsimonious/tests/test_benchmarks.py"]
    assert forced["tests"]["host_timing_probes"] == []


def test_package_tox_traceback_option_selects_in_package_suite(tmp_path):
    source = _package_suite(tmp_path)
    (source / "tox.ini").write_text(
        "[tox]\nenvlist = py38, py312\n\n[testenv]\n"
        "commands = py.test --tb=native {posargs:parsimonious}\n"
        "deps =\n  pytest\n")
    contract = project_contract(source, "parsimonious", "0.11.0",
                                infer_adapter(source, "parsimonious", "0.11.0"))
    assert contract["tests"]["files"] == ["parsimonious/tests/test_grammar.py"]
    assert contract["tests"]["runner"] == "pytest"
    assert contract["tests"]["profile"] == "tox:testenv"
    assert contract["dependencies"]["selected_test_profile"] == "tox:testenv"
    assert contract["dependencies"]["selection_required"] is False
    assert contract["dependencies"]["test"] == ["pytest"]
    from harness.cloud import _preflight_intake
    intake = _preflight_intake(str(source))
    assert intake["test_count"] == 1
    assert intake["selected_test_profile"] == "tox:testenv"


def test_traceback_option_accepts_separate_style_and_rejects_unknown_style(tmp_path):
    source = _package_suite(tmp_path)
    (source / "tox.ini").write_text("[testenv]\ndeps=pytest\ncommands=pytest --tb native parsimonious\n")
    contract = project_contract(source, "parsimonious", "0.11.0",
                                infer_adapter(source, "parsimonious", "0.11.0"))
    assert contract["tests"]["files"] == ["parsimonious/tests/test_grammar.py"]
    assert contract["tests"]["profile"] == "tox:testenv"
    (source / "tox.ini").write_text("[testenv]\ndeps=pytest\ncommands=pytest --tb=custom parsimonious\n")
    contract = project_contract(source, "parsimonious", "0.11.0",
                                infer_adapter(source, "parsimonious", "0.11.0"))
    assert contract["discovery"]["tox"]["tox:testenv"]["unsupported"] == "unsupported pytest traceback style"
    assert contract["tests"]["files"] == ["parsimonious/tests/test_grammar.py"]
    assert contract["tests"]["runner"] == "pytest"
    assert contract["dependencies"]["selected_test_profile"] == "optional-dependencies:testing"


def test_src_package_tests_are_selected_without_a_top_level_suite(tmp_path):
    source = tmp_path / "widget"
    tests = source / "src" / "widget" / "tests"
    tests.mkdir(parents=True)
    (source / "src" / "widget" / "__init__.py").write_text("x = 1\n")
    (tests / "test_widget.py").write_text("def test_ok():\n    pass\n")
    (source / "pyproject.toml").write_text('[project]\nname="widget"\nversion="1"\n')
    contract = project_contract(source, "widget", "1", infer_adapter(source, "widget", "1"))
    assert contract["tests"]["files"] == ["src/widget/tests/test_widget.py"]
    assert contract["tests"]["runner"] == "pytest"
    assert contract["tests"]["roots"] == ["src/widget/tests"]


def test_explicit_testpaths_are_not_widened_by_package_tests(tmp_path):
    source = source_tree(tmp_path)
    hidden = source / "demo" / "tests"
    hidden.mkdir()
    (hidden / "test_hidden.py").write_text("def test_hidden():\n    pass\n")
    with (source / "pyproject.toml").open("a") as handle:
        handle.write('[tool.pytest.ini_options]\ntestpaths=["tests"]\n')
    contract = project_contract(source, "demo", "1.2.3", infer_adapter(source, "demo", "1.2.3"))
    assert contract["tests"]["files"] == ["tests/test_demo.py"]


def test_pytest_patterns_and_tox_paths_are_preserved(tmp_path):
    source = source_tree(tmp_path)
    (source / "qa").mkdir()
    (source / "qa/check_selected.py").write_text("def test_selected(): pass\n")
    with (source / "pyproject.toml").open("a") as file:
        file.write('[tool.pytest.ini_options]\ntestpaths=["tests"]\npython_files=["check_*.py"]\n')
    (source / "qa/check_fixture.py").write_text("This is ignored by upstream pytest.\n")
    with (source / "pyproject.toml").open("a") as file:
        file.write('addopts=["--ignore=qa/check_fixture.py"]\n')
    (source / "tox.ini").write_text('[testenv]\ncommands=python -m pytest ' + "\\" + '\n  qa\n')
    spec = prepare_project(str(source), root=tmp_path / "controller", discovery_only=True)
    assert spec.tests == ["qa/check_selected.py"]
    assert spec.contract["tests"]["config"] == "pyproject.toml"
    assert not (Path(spec.root) / ".git").exists()


def test_failed_intake_is_transactional_and_correctable(tmp_path):
    source = source_tree(tmp_path)
    (source / "pyproject.toml").write_text('[build-system]\nrequires=[]\nbuild-backend="unknown.backend"\n[project]\nname="demo"\nversion="1.2.3"\n')
    controller = tmp_path / "controller"
    with pytest.raises(DiscoveryError, match="unsupported-build-backend"):
        prepare_project(str(source), root=controller)
    assert list((controller / "runs/projects").iterdir()) == []
    override = tmp_path / "override.json"
    override.write_text(json.dumps({"contract": {"project_build": {"backend": "setuptools.build_meta", "requires": ["setuptools"]}}}))
    spec = prepare_project(str(source), root=controller, adapter=override)
    assert load_project(spec.id, controller).contract["project_build"]["backend"] == "setuptools.build_meta"


def test_invalid_metadata_is_not_silently_legacy(tmp_path):
    source = source_tree(tmp_path)
    (source / "pyproject.toml").write_text('[invalid')
    with pytest.raises(DiscoveryError, match="invalid-project-metadata"):
        prepare_project(str(source), root=tmp_path / "controller")


def test_lock_groups_allow_conflicting_versions_and_detect_tampering(tmp_path):
    artifacts = tmp_path / "artifacts"
    build = wheel(tmp_path / "inputs", "conflict", "1", {"conflict.py": b"value=1\n"})
    execution = wheel(tmp_path / "inputs", "conflict", "2", {"conflict.py": b"value=2\n"})
    def group(path):
        return {"artifacts": [{"filename": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}]}
    lock = {"schema_version": 2, "build": group(build), "execution": group(execution),
            "python": platform.python_version(), "platform": sysconfig.get_platform()}
    lock["sha256"] = project_build._digest(lock)
    for name, path in (("build", build), ("execution", execution)):
        directory = artifacts / lock["sha256"] / name
        directory.mkdir(parents=True)
        shutil.copy(path, directory)
    (tmp_path / "project.json").write_text(json.dumps({"environment_lock": lock}))
    assert locked_wheels(tmp_path, artifacts, group="build")[0].name == build.name
    assert locked_wheels(tmp_path, artifacts)[0].name == execution.name
    foreign = {**lock, "platform": "another-platform"}
    foreign["sha256"] = project_build._digest({key: value for key, value in foreign.items() if key != "sha256"})
    (tmp_path / "project.json").write_text(json.dumps({"environment_lock": foreign}))
    with pytest.raises(BuildBlocker, match="environment-target-mismatch"):
        locked_wheels(tmp_path, artifacts)
    (tmp_path / "project.json").write_text(json.dumps({"environment_lock": lock}))
    locked_wheels(tmp_path, artifacts)[0].write_bytes(b"tampered")
    with pytest.raises(BuildBlocker, match="missing or changed"):
        locked_wheels(tmp_path, artifacts)


def test_cli_exposes_intake_options():
    from harness.cli import parser
    args = parser().parse_args(["configure-project", "demo", "--subdirectory", "pkg", "--test-profile", "dependency-groups:test", "--resolve-dependencies"])
    assert args.subdirectory == "pkg" and args.resolve_dependencies


def test_metadata_python_and_identity_blockers(tmp_path):
    contract = {"distribution": {"name": "demo", "version": "1"}}
    for metadata, code in [
        ("Name: other\nVersion: 1\n", "distribution-identity-changed"),
        ("Name: demo\nVersion: 2\n", "distribution-identity-changed"),
        ("Name: demo\nVersion: 1\nRequires-Python: >=3.13\n", "unsupported-python-version"),
    ]:
        with pytest.raises(BuildBlocker, match=code):
            project_build._read_metadata(metadata, contract)


@pytest.mark.parametrize("runner", ["pytest", "unittest", "doctest"])
def test_empty_suites_never_pass(tmp_path, runner):
    from harness.runtime import clean_env
    test = tmp_path / "test_empty.py"
    test.write_text('"""No executable tests."""\n')
    request, output = tmp_path / "request.json", tmp_path / "result.json"
    request.write_text(json.dumps({"installed_site": str(tmp_path), "suite_root": str(tmp_path),
        "modules": [], "runner": runner, "files": [str(test)],
        "arguments": ["-q", "-c", "/dev/null", "--rootdir", str(tmp_path), str(test)]}))
    result = subprocess.run([sys.executable, "-I", str(ROOT / "harness/project_test_runner.py"), str(request), str(output)],
        cwd=tmp_path, env=clean_env(tmp_path), capture_output=True, text=True, timeout=30)
    assert result.returncode == 1
    evidence = json.loads(output.read_text())
    assert not evidence["passed"] and evidence["blocker"]["code"] == "empty-test-suite"


def test_test_helpers_and_shadowing_are_explicit(tmp_path):
    from harness.project_tests import _copy_suite
    source = source_tree(tmp_path)
    (source / "fixtures").mkdir()
    (source / "fixtures/input.txt").write_text("fixture")
    (source / "helpers.py").write_text("value=42\n")
    contract = project_contract(source, "demo", "1.2.3", infer_adapter(source, "demo", "1.2.3"))
    contract["tests"]["support_paths"] = ["helpers.py", "fixtures"]
    selected = _copy_suite(source, tmp_path / "suite", contract)
    assert len(selected) == 1
    assert (tmp_path / "suite/fixtures/input.txt").read_text() == "fixture"
    assert (tmp_path / "suite/helpers.py").read_text() == "value=42\n"
    assert not (tmp_path / "suite/demo").exists()


def test_construct_21070_sdist_gets_only_its_pinned_upstream_test_helper(tmp_path):
    import tarfile
    from harness.project_tests import _copy_suite
    source = tmp_path / "source"
    (source / "tests").mkdir(parents=True)
    archive = Path(__file__).parent.parent / "harness/test_support/construct-2.10.70-tests.tar.gz"
    with tarfile.open(archive, "r:gz") as bundle:
        (source / "tests/test_core.py").write_bytes(
            bundle.extractfile("tests/test_core.py").read())
    contract = {"distribution": {"name": "construct", "version": "2.10.70"},
        "imports": {"modules": ["construct"]},
        "source": {"subdirectory": "."},
        "tests": {"files": ["tests/test_core.py"], "roots": ["tests"], "support_paths": []}}
    selected = _copy_suite(source, tmp_path / "suite", contract)
    helper = tmp_path / "suite/tests/declarativeunittest.py"
    assert selected == [str(tmp_path / "suite/tests/test_core.py")]
    assert helper.is_file()
    assert (tmp_path / "suite/tests/gallery/blobs/SharpZipLib0860-dotnet20.dll").is_file()
    assert (tmp_path / "suite/tests/__init__.py").is_file()


def test_toml_release_stages_conformance_corpus_without_changing_source(tmp_path):
    from harness.project_tests import _copy_suite
    source = tmp_path / "source"
    (source / "tests").mkdir(parents=True)
    (source / "tests/test_api.py").write_text("def test_data(): pass\n")
    contract = {"distribution": {"name": "toml", "version": "0.10.2"},
                "imports": {"modules": ["toml"]},
                "tests": {"files": ["tests/test_api.py"], "roots": ["tests"]}}
    _copy_suite(source, tmp_path / "suite", contract)
    assert len(list((tmp_path / "suite/toml-test/tests").rglob("*.toml"))) > 100
    assert not (source / "toml-test").exists()
    contract["distribution"]["version"] = "0.10.3"
    _copy_suite(source, tmp_path / "other", contract)
    assert not (tmp_path / "other/toml-test").exists()


def test_jmespath_release_stages_pinned_tests_without_modifying_source(tmp_path):
    from harness.project_tests import _copy_suite
    source = tmp_path / "source"
    (source / "tests").mkdir(parents=True)
    test = source / "tests/test_compliance.py"
    test.write_text("from tests import OrderedDict\n")
    contract = {"distribution": {"name": "jmespath", "version": "1.1.0"},
                "imports": {"modules": ["jmespath"]},
                "tests": {"files": ["tests/test_compliance.py"], "roots": ["tests"]}}
    _copy_suite(source, tmp_path / "suite", contract)
    assert (tmp_path / "suite/tests/__init__.py").is_file()
    assert len(list((tmp_path / "suite/tests/compliance").glob("*.json"))) == 16
    assert (tmp_path / "suite/tests/legacy/literal.json").is_file()
    assert not (source / "tests/__init__.py").exists()
    assert test.read_text() == "from tests import OrderedDict\n"
    contract["distribution"]["version"] = "1.1.1"
    _copy_suite(source, tmp_path / "other", contract)
    assert not (tmp_path / "other/tests/compliance").exists()


@pytest.mark.parametrize("unsafe", [False, True])
def test_pinned_support_rejects_changed_bytes_and_unsafe_paths(tmp_path, unsafe):
    import tarfile
    from harness.project_tests import _copy_pinned_support
    archive = tmp_path / "support.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        info = tarfile.TarInfo("toml-test/../../escape" if unsafe else "toml-test/fixture")
        info.size = 1
        bundle.addfile(info, io.BytesIO(b"x"))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest() if unsafe else "0" * 64
    with pytest.raises(ValueError, match="unsafe path" if unsafe else "support changed"):
        _copy_pinned_support(archive, digest, tmp_path / "suite", root="toml-test", label="fixture")
    assert not (tmp_path / "escape").exists()


def test_private_package_tests_preserve_relative_imports(tmp_path):
    source = tmp_path / "source"
    tests = source / "demo/_tests"
    tests.mkdir(parents=True)
    (source / "demo/__init__.py").write_text("value=1\n")
    (tests / "__init__.py").write_text("")
    (tests / "test_demo.py").write_text("from .. import value\ndef test_value(): assert value == 1\n")
    contract = project_contract(source, "demo", "1", infer_adapter(source, "demo", "1"))
    assert contract["tests"]["files"] == ["demo/_tests/test_demo.py"]
    from harness.project_tests import _copy_suite, _install_package_tests
    site = tmp_path / "site"
    (site / "demo").mkdir(parents=True)
    staged = _copy_suite(source, tmp_path / "suite", contract)
    installed = _install_package_tests(staged, tmp_path / "suite", site, contract)
    assert installed == [str(site / "demo/_tests/test_demo.py")]
    assert (site / "demo/_tests/__init__.py").is_file()


def test_unittest_runner_reports_executed_count_without_skips(tmp_path):
    from harness.runtime import ROOT
    tests = tmp_path / "tests.py"
    tests.write_text("import unittest\nclass T(unittest.TestCase):\n"
                     " def test_ok(self): pass\n @unittest.skip('upstream skip')\n def test_skip(self): pass\n")
    request, output = tmp_path / "request.json", tmp_path / "result.json"
    request.write_text(json.dumps({"runner": "unittest", "installed_site": str(tmp_path),
                                   "suite_root": str(tmp_path), "modules": [], "files": [str(tests)]}))
    process = subprocess.run([sys.executable, "-I", str(ROOT / "harness/project_test_runner.py"), str(request), str(output)],
                             capture_output=True, text=True, timeout=30)
    assert process.returncode == 0, process.stderr
    result = json.loads(output.read_text())
    assert result["passed"] and result["count"] == 2 and result["executed"] == 1


@pytest.fixture
def offline_wheels(tmp_path, monkeypatch):
    """All resolver subprocesses are forced to the explicitly prepared local corpus."""
    cache = ROOT / ".toolchain" / f"intake-fixtures-{platform.system().lower()}-{platform.machine().lower()}"
    if not (cache / "lock.json").is_file():
        pytest.skip("prepare binary fixtures explicitly with scripts/prepare_intake_fixtures.py, then test offline")
    lock = json.loads((cache / "lock.json").read_text())
    local = tmp_path / "offline-wheels"
    local.mkdir()
    for record in lock["artifacts"]:
        path = cache / "wheels" / record["filename"]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == record["sha256"]
        shutil.copy(path, local)
    original = subprocess.run
    def run(argv, **kwargs):
        if "download" in argv and "pip" in argv:
            argv = [*argv, "--no-index", "--find-links", str(local)]
        if len(argv) >= 3 and argv[1:3] == ["pip", "compile"]:
            argv = [*argv, "--no-index", "--find-links", str(local)]
        return original(argv, **kwargs)
    monkeypatch.setattr(project_build.subprocess, "run", run)
    return local


@pytest.mark.parametrize("backend,requirement", [("pdm.backend", "pdm-backend==2.4.3"), ("uv_build", "uv_build==0.13.7")])
def test_real_backends_prepare_build_and_baseline_offline(tmp_path, offline_wheels, backend, requirement):
    source = source_tree(tmp_path)
    (source / "src").mkdir()
    shutil.move(source / "demo", source / "src/demo")
    (source / "src/demo/resource.txt").write_text("preserved resource\n")
    (source / "pyproject.toml").write_text(f'[build-system]\nrequires=["{requirement}"]\nbuild-backend="{backend}"\n'
        '[project]\nname="demo"\nversion="1.2.3"\n[project.scripts]\ndemo-cli="demo:value"\n')
    controller = tmp_path / "controller"
    spec = prepare_project(str(source), root=controller)
    original = _hash_tree(Path(spec.root) / "reference")
    spec = resolve_project_environment(spec.id, controller)
    assert spec.environment_lock["schema_version"] == 2
    result = baseline_project(spec, load_config())
    assert result["result"]["passed"], result
    assert _hash_tree(Path(spec.root) / "reference") == original
    assert result["result"]["provenance"]["demo"]
    built = result["result"]["reference_wheel"]["path"]
    with zipfile.ZipFile(built) as archive:
        assert archive.read("demo/resource.txt") == b"preserved resource\n"
        assert any(name.endswith("entry_points.txt") for name in archive.namelist())
    if backend == "pdm.backend":
        from harness.project_analysis import ProjectProfiler
        profile = ProjectProfiler(spec).baseline()
        assert profile["passed"], profile
        assert any(item["path"] == "src/demo/__init__.py" and item["function"] == "value" for item in profile["hotspots"])
        from harness.sandbox import sandbox_for
        from harness.project_tests import run_project_tests
        project = Path(spec.root)
        sandbox = sandbox_for(project, [project / "reference", project / "candidate", Path(built), project / "runs/controller/project-artifacts", ROOT / ".venv", ROOT / "harness"], [], project / "runs/sandbox/candidate-test")
        sandbox.preflight()
        (project / "candidate/src/demo/__init__.py").write_text("def value(x): return 999\n")
        candidate = run_project_tests(project, spec.contract, Path(built), project / "runs/controller/project-artifacts", sandbox, tree="candidate")
        assert candidate["passed"], candidate  # installed wheel wins over edited checkout
        (project / "candidate/conftest.py").write_text("import sys\nsys.path.insert(0, " + repr(str(project / "reference/src")) + ")\nsys.modules.pop('demo', None)\n")
        shadow = run_project_tests(project, spec.contract, Path(built), project / "runs/controller/project-artifacts", sandbox, tree="candidate")
        assert not shadow["passed"]
        assert "provenance failed" in shadow["blocker"]["reason"]


@pytest.mark.parametrize("fallback", [False, True])
def test_dynamic_metadata_split_environments_plugins_and_refresh(tmp_path, offline_wheels, monkeypatch, fallback):
    source = source_tree(tmp_path)
    backend = (ROOT / "tests/fixtures/intake/backend.py").read_text()
    if fallback:
        start = backend.index("def prepare_metadata_for_build_wheel")
        stop = backend.index("def build_wheel", start)
        backend = backend[:start] + backend[stop:]
    backend += "\ntry:\n    Path(" + repr(str(ROOT / ".toolchain" / ("project-installer-24.2-" + platform.system().lower() + "-" + platform.machine().lower()) / "untrusted-canary")) + ").write_text('unsafe')\nexcept OSError:\n    pass\nelse:\n    raise AssertionError('trusted installer was writable')\n"
    wheel(offline_wheels, "intake-fixture-backend", "1", {"intake_fixture_backend.py": backend.encode()})
    wheel(offline_wheels, "conflict", "1", {"conflict.py": b"value=1\n"})
    wheel(offline_wheels, "conflict", "2", {"conflict.py": b"value=2\n"})
    # Deliberately conflict with the controller SDK version using a minimal
    # runtime wheel fixture. The actual controller SDK is never replaced.
    wheel(offline_wheels, "anthropic", "1", {"anthropic/__init__.py": b"__version__='fixture-runtime'\n"})
    wheel(offline_wheels, "build-helper", "1", {"build_helper.py": b"value=1\n"})
    wheel(offline_wheels, "test-helper", "1", {"locked_plugin.py": b"import pytest\n@pytest.fixture\ndef locked_fixture(): return 42\n"},
          entrypoints="[pytest11]\nlocked_fixture = locked_plugin\n")
    registered = project_adapter.PROJECT_BUILD_BACKENDS | {"intake_fixture_backend"}
    monkeypatch.setattr(project_adapter, "PROJECT_BUILD_BACKENDS", registered)
    monkeypatch.setattr(project_build, "PROJECT_BUILD_BACKENDS", registered)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "never-forward-this")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "never-forward-this-either")
    (source / "pyproject.toml").write_text('[build-system]\nrequires=["intake-fixture-backend==1", "conflict==1"]\n'
        'build-backend="intake_fixture_backend"\n[project]\nname="demo"\ndynamic=["version", "dependencies"]\n')
    (source / "fixture-metadata.txt").write_text('Metadata-Version: 2.2\nName: demo\nVersion: 1.2.3\n'
        'Requires-Python: >=3.12\nRequires-Dist: conflict==2\nRequires-Dist: anthropic==1\nProvides-Extra: tests\nRequires-Dist: test-helper==1; extra == "tests"\n\n')
    (source / "tests/test_demo.py").write_text('import demo, conflict, anthropic\ndef test_value(locked_fixture):\n'
        '    assert demo.value(1) == 2 and conflict.value == 2 and locked_fixture == 42\n'
        '    assert anthropic.__version__ == "fixture-runtime"\n')
    controller = tmp_path / "controller"
    spec = prepare_project(str(source), root=controller)
    original = _hash_tree(Path(spec.root) / "reference")
    approval = approve_project_guide(spec.id, "offline reviewer", controller)
    spec = resolve_project_environment(spec.id, controller)
    assert approval["configuration_hash"] != spec.configuration_hash
    assert spec.adapter["distribution"]["version"] == "1.2.3"
    assert spec.environment_lock["selected_test_profile"] == "metadata-extra:tests"
    builds = {item["name"]: item["version"] for item in spec.environment_lock["build"]["artifacts"]}
    executions = {item["name"]: item["version"] for item in spec.environment_lock["execution"]["artifacts"]}
    assert builds["conflict"] == "1" and executions["conflict"] == "2"
    assert "build-helper" in builds and "build-helper" not in executions
    report = baseline_project(spec, load_config())
    assert report["result"]["passed"], report
    assert report["result"]["count"] == 1
    assert _hash_tree(Path(spec.root) / "reference") == original
    assert not (Path(spec.root) / "reference/backend-wrote-only-to-copy.txt").exists()
    if not fallback:
        from harness.sandbox import sandbox_for
        project = Path(spec.root)
        metadata_path = project / "candidate/fixture-metadata.txt"
        metadata_path.write_text(metadata_path.read_text().replace("Requires-Dist: conflict==2", "Requires-Dist: conflict>=2"))
        sandbox = sandbox_for(project, [project / "reference", project / "candidate", project / "runs/controller/project-artifacts", ROOT / ".venv", ROOT / "harness"], [], project / "runs/sandbox/metadata-change")
        with pytest.raises(BuildBlocker, match="project-metadata-changed"):
            project_build.build_source_wheel(project, spec.contract, project / "runs/controller/project-artifacts", sandbox, tree="candidate")
    project_file = Path(spec.root) / "project.json"
    before = project_file.read_bytes()
    def unavailable(*args, **kwargs):
        raise BuildBlocker("resolve", "dependency-artifact-unavailable", "offline fixture", "restore artifact")
    monkeypatch.setattr(project_build, "_download_group", unavailable)
    with pytest.raises(BuildBlocker, match="dependency-artifact-unavailable"):
        resolve_project_environment(spec.id, controller)
    assert project_file.read_bytes() == before
    assert load_project(spec.id, controller).environment_lock == spec.environment_lock
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt()
    monkeypatch.setattr(project_build, "_download_group", interrupted)
    with pytest.raises(KeyboardInterrupt):
        resolve_project_environment(spec.id, controller)
    assert project_file.read_bytes() == before
    assert not list((Path(spec.root) / "runs/controller/project-artifacts").glob(".prepare-*"))


@pytest.mark.parametrize("runner,body", [
    ("unittest", "import unittest, demo\nclass Tests(unittest.TestCase):\n    def test_value(self): self.assertEqual(demo.value(2), 3)\n"),
    ("doctest", '\"\"\"\n>>> import demo\n>>> demo.value(2)\n3\n\"\"\"\n'),
])
def test_standard_runners_against_installed_wheel(tmp_path, offline_wheels, runner, body):
    source = source_tree(tmp_path)
    (source / "pyproject.toml").write_text('[build-system]\nrequires=["pdm-backend==2.4.3"]\nbuild-backend="pdm.backend"\n'
        '[project]\nname="demo"\nversion="1.2.3"\n')
    (source / "tests/test_demo.py").write_text(body)
    override = tmp_path / "override.json"
    override.write_text(json.dumps({"contract": {"tests": {"runner": runner}}}))
    controller = tmp_path / "controller"
    spec = prepare_project(str(source), root=controller, adapter=override)
    spec = resolve_project_environment(spec.id, controller)
    report = baseline_project(spec, load_config())
    assert report["result"]["passed"], report
    assert report["result"]["count"] > 0


def test_binary_resolver_never_executes_transitive_source(tmp_path, offline_wheels):
    import tarfile
    sentinel = tmp_path / "must-not-execute"
    source = tmp_path / "malicious-source"
    source.mkdir()
    (source / "setup.py").write_text("from pathlib import Path\nPath(" + repr(str(sentinel)) + ").write_text('unsafe')\n")
    archive = tmp_path / "malicious-1.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(source, arcname="malicious-1")
    wheel(offline_wheels, "bad-dependency", "1", {"bad.py": b""}, requires=["malicious @ " + archive.as_uri()])
    installer = project_build._installer_python(tmp_path / "tools", ROOT / ".venv/bin/python")
    with pytest.raises((BuildBlocker, DiscoveryError)):
        project_build._download_group(tmp_path, ["bad-dependency==1"], [], tmp_path / "download", installer)
    assert not sentinel.exists()


def test_binary_resolver_allows_only_pip_platform_identity_probes():
    from harness.project_resolver import forbid_build_processes
    forbid_build_processes("subprocess.Popen", ("/usr/bin/lsb_release", ["lsb_release", "-a"], None, None))
    forbid_build_processes("subprocess.Popen", ("/usr/bin/uname", ["uname", "-rs"], None, None))
    with pytest.raises(RuntimeError, match="cannot launch build processes"):
        forbid_build_processes("subprocess.Popen", ("/usr/bin/python3", ["python3", "setup.py", "build"], None, None))
    with pytest.raises(RuntimeError, match="cannot launch build processes"):
        forbid_build_processes("subprocess.Popen", ("/usr/bin/uname", ["uname", "-a"], None, None))


def test_wheel_identity_ignores_vendored_dist_info_metadata(tmp_path):
    artifact = tmp_path / "flit_core.whl"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr("flit_core-3.12.0.dist-info/METADATA", b"Name: flit_core\nVersion: 3.12.0\n\n")
        archive.writestr("flit_core/vendor/tomli-1.2.3.dist-info/METADATA", b"Name: tomli\nVersion: 1.2.3\n\n")
    with zipfile.ZipFile(artifact) as archive:
        assert project_build._wheel_metadata_paths(archive) == ["flit_core-3.12.0.dist-info/METADATA"]


def test_controller_installer_cache_is_platform_specific():
    from harness.project_build import controller_installer_root
    expected = f"project-installer-24.2-{platform.system().lower()}-{platform.machine().lower()}"
    assert controller_installer_root().name == expected
