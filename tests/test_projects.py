import json
import base64
import csv
import hashlib
import io
import platform
import asyncio
import copy
from pathlib import Path
import sys
import sysconfig
from types import ModuleType, SimpleNamespace

import pytest

from harness.project_analysis import (ProjectProfiler, paired_compare, rank_hotspots,
                                      validate_workloads, workload_hash)
from harness.config import load_config
from harness.projects import (approve_project_guide, configure_project, load_project,
                              prepare_project, live_preflight_project)
from harness.git import Git
from harness.project_workflow import (_implementation_review_session, _prepare_writer_task,
                                      _pristine_review_source)
from harness.project_benchmark import native_extension_names, run_manifest, snapshot
from harness.project_package import install_wheel
from harness.project_workflow import ProjectChecks
from harness import project_workflow
from harness.project_workflow import create_project_run, execute_project_run, profile_project
from harness.sandbox import MacSandbox
from harness.runtime import ROOT
from harness.llm import FakeClient, fake_response
from harness.store import Store


def test_implementation_review_uses_pristine_source_and_prompt_scoped_session(tmp_path):
    task = tmp_path / "task"
    reference = task / "reference/segno/encoder.py"
    reference.parent.mkdir(parents=True)
    reference.write_text("def mask_scores(matrix): return sum(matrix)\n")
    assert _pristine_review_source(task, "reference/segno/encoder.py") == reference.read_text()
    with pytest.raises(ValueError, match="unsafe"):
        _pristine_review_source(task, "reference/../../outside.py")
    assert _implementation_review_session("review A") == _implementation_review_session("review A")
    assert _implementation_review_session("review A") != _implementation_review_session("review B")


def test_mapped_tests_mount_and_import_pinned_project_test_dependencies(tmp_path, monkeypatch):
    task = tmp_path / "task"
    test = task / "candidate/tests/test_sample.py"
    test.parent.mkdir(parents=True)
    test.write_text("def test_sample(): pass\n")
    (task / "project.json").write_text(json.dumps({"adapter": {
        "test_roots": ["tests"], "import_root": ".", "module_name": "sample"}}))
    installed = task / "runs/installed-site"
    installed.mkdir(parents=True)
    dependencies = tmp_path / "pinned-test-deps"
    (dependencies / "png").mkdir(parents=True)

    observed = {}

    class FakeSandbox:
        def __init__(self, scratch):
            self.scratch = scratch

        def preflight(self):
            pass

        def run(self, argv, **kwargs):
            observed["argv"] = argv
            observed["env"] = kwargs["extra_env"]
            return SimpleNamespace(argv=argv, returncode=0, output="", seconds=0.01,
                                   timed_out=False)

    def fake_sandbox_for(root, readable, writable, scratch):
        observed["readable"] = readable
        return FakeSandbox(scratch)

    monkeypatch.setattr(project_workflow, "sandbox_for", fake_sandbox_for)
    checks = ProjectChecks(task, SimpleNamespace(scratch=task / "scratch"),
                           ["candidate/tests/test_sample.py"], 30, 2000,
                           test_dependencies=dependencies)
    checks.installed_site = installed

    result = checks.run("mapped_tests")

    assert result["returncode"] == 0
    assert dependencies in observed["readable"]
    assert observed["env"]["PYTHONPATH"] == f"{installed}:{dependencies}"


def project_source(tmp_path):
    source = tmp_path / "demo"
    package = source / "demo"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("def value(x):\n    return x + 1\n")
    tests = source / "tests"
    tests.mkdir()
    (tests / "test_value.py").write_text("def test_value():\n    from demo import value\n    assert value(1) == 2\n")
    (source / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "1.2.3"\n')
    return source


def test_prepare_pins_source_and_guide(tmp_path):
    spec = prepare_project(str(project_source(tmp_path)), root=tmp_path / "controller")
    restored = load_project(spec.id, root=tmp_path / "controller")
    assert restored.source_hash == spec.source_hash
    assert restored.package == "demo"
    assert restored.tests == ["tests/test_value.py"]
    assert (Path(spec.root) / "candidate/demo/__init__.py").read_text() == "def value(x):\n    return x + 1\n"
    assert spec.adapter["layout"] == "flat-package"
    assert spec.configuration_hash


def test_project_test_requirements_are_constrained_and_secret_free(tmp_path, monkeypatch):
    reference = tmp_path / "reference"
    (reference / "tests").mkdir(parents=True)
    requirements = reference / "tests/requirements.txt"
    requirements.write_text("pypng~=0.0.20\n")
    profiler = ProjectProfiler.__new__(ProjectProfiler)
    profiler.root = tmp_path
    profiler.spec = SimpleNamespace(reference="reference")
    profiler.scratch = tmp_path / "scratch"
    profiler.dependencies = profiler.scratch / "deps"
    profiler.timeout = 15
    profiler.dependency_report = None
    observed = {}

    def install(argv, **kwargs):
        observed.update(argv=argv, env=kwargs["env"], cwd=kwargs["cwd"])
        report = Path(argv[argv.index("--report") + 1])
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(json.dumps({"install": [{"metadata": {"name": "pypng",
                                                                  "version": "0.20220715.0"}}]}))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("harness.project_analysis.subprocess.run", install)
    monkeypatch.setenv("DIGITALOCEAN_TOKEN", "canary-do-secret")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "canary-model-secret")
    result = profiler._install_test_dependencies()
    assert result["resolved"] == [("pypng", "0.20220715.0")]
    assert "--only-binary=:all:" in observed["argv"]
    assert str(ROOT / "requirements.lock") in observed["argv"]
    assert "DIGITALOCEAN_TOKEN" not in observed["env"]
    assert "DEEPSEEK_API_KEY" not in observed["env"]
    assert "canary-do-secret" not in json.dumps(result)
    assert "canary-model-secret" not in json.dumps(result)


def test_project_test_requirements_reject_install_directives(tmp_path, monkeypatch):
    reference = tmp_path / "reference"
    (reference / "tests").mkdir(parents=True)
    (reference / "tests/requirements.txt").write_text("-e git+https://example.test/pkg\n")
    profiler = ProjectProfiler.__new__(ProjectProfiler)
    profiler.root = tmp_path
    profiler.spec = SimpleNamespace(reference="reference")
    profiler.scratch = tmp_path / "scratch"
    profiler.dependencies = profiler.scratch / "deps"
    profiler.timeout = 15
    with pytest.raises(ValueError, match="unsupported test dependency entry"):
        profiler._install_test_dependencies()


@pytest.mark.parametrize("layout,relative", [
    ("flat", "demo/__init__.py"), ("src", "src/demo/__init__.py"),
    ("module", "demo.py"),
])
def test_adapter_infers_supported_layouts(tmp_path, layout, relative):
    source = tmp_path / layout
    target = source / relative
    target.parent.mkdir(parents=True)
    target.write_text("def value(x):\n    return x + 1\n")
    tests = source / "tests"
    tests.mkdir()
    (tests / "test_value.py").write_text("def test_value(): pass\n")
    spec = prepare_project(str(source), root=tmp_path / f"controller-{layout}")
    assert spec.adapter["layout"] == {"flat": "flat-package", "src": "src-package",
                                       "module": "single-module"}[layout]
    assert load_project(spec.id, root=tmp_path / f"controller-{layout}").configuration_hash == spec.configuration_hash


@pytest.mark.skipif(platform.system() != "Darwin", reason="the project adapter builds in the macOS sandbox")
@pytest.mark.parametrize("layout", ["flat-package", "src-package", "single-module"])
def test_supported_layouts_build_and_import_isolated_wheels_offline(tmp_path, layout):
    source = tmp_path / layout
    package_root = source / ("src" if layout == "src-package" else "")
    if layout == "single-module":
        (package_root).mkdir(parents=True)
        (package_root / "demo.py").write_text("def value(x): return x + 1\n")
    else:
        package = package_root / "demo"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("def value(x): return x + 1\n")
        (package / "payload.json").write_text('{"layout": "' + layout + '"}\n')
    tests = source / "tests"
    tests.mkdir(parents=True)
    (tests / "test_value.py").write_text("def test_value(): pass\n")
    (source / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "1.0.0"\n')
    spec = prepare_project(str(source), root=tmp_path / "controller")
    approve_project_guide(spec.id, "fixture reviewer", tmp_path / "controller")
    task, _ = _prepare_writer_task(spec, "wheel-" + layout)
    scratch = task / "runs/sandbox/layout-wheel"
    sandbox = MacSandbox(task, [task / "candidate", ROOT / ".toolchain", ROOT / ".venv"], [], scratch)
    sandbox.preflight()
    checks = ProjectChecks(task, sandbox, ["candidate/tests/test_value.py"], 300, 20_000)
    wheel = checks.run("wheel")
    assert wheel["returncode"] == 0, wheel["output"]
    assert wheel["installation"]["import_check"]["returncode"] == 0
    site = checks.installed_site
    public_path = site / ("demo.py" if layout == "single-module" else "demo/__init__.py")
    assert public_path.is_file()
    assert str(site.resolve()) in wheel["installation"]["import_check"]["module_file"]
    if layout != "single-module":
        assert (site / "demo/payload.json").read_text() == '{"layout": "' + layout + '"}\n'


@pytest.mark.skipif(platform.system() != "Darwin", reason="the complete project workflow uses the macOS sandbox")
@pytest.mark.parametrize("layout", ["flat-package", "src-package", "single-module"])
def test_fake_client_project_workflow_accepts_each_supported_layout(tmp_path, layout):
    source = tmp_path / "source"
    source_root = source / ("src" if layout == "src-package" else "")
    if layout == "single-module":
        source_root.mkdir(parents=True)
        source_file = source_root / "demo.py"
    else:
        source_file = source_root / "demo/__init__.py"
        source_file.parent.mkdir(parents=True)
    source_file.write_text('''def value(n):
    if n < 0:
        raise ValueError("negative")
    if n == 0:
        return 0
    total = 0
    for i in range(n):
        total += (i * 31) % 17
    return total
''')
    tests = source / "tests"
    tests.mkdir(parents=True)
    (tests / "test_value.py").write_text('''import pytest
from demo import value

def test_positive():
    assert value(2) == 14

def test_fallback():
    assert value(0) == 0

def test_invalid():
    with pytest.raises(ValueError, match="negative"):
        value(-1)
''')
    (source / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "1.0.0"\n')
    controller = tmp_path / "controller"
    spec = prepare_project(str(source), root=controller)
    approve_project_guide(spec.id, "fixture reviewer", controller)
    config = copy.deepcopy(load_config())
    config["limits"].update(max_turns=300, max_tokens=50_000_000, max_cost_usd=100.0,
                            max_output_tokens=8192, command_timeout=300)
    profile_status = profile_project(spec, config)
    assert profile_status["passed"]
    assert profile_status["pytest_exit"] == 0
    assert "tests" not in profile_status
    profile = json.loads((Path(spec.root) / "runs/bundle/research-profile.json").read_text())
    hotspot = next(row for row in profile["hotspots"] if row["function"] == "value")
    module = spec.adapter["module_name"]
    workloads = [
        {"id": "valid", "module": module, "function": "value", "role": "primary",
         "args": [5000], "kwargs": {}, "native_observation_module": module,
         "native_calls_per_call": 1, "native_required": True, "case": "valid"},
        {"id": "boundary", "module": module, "function": "value", "role": "regression",
         "args": [1], "kwargs": {}, "native_observation_module": module,
         "native_calls_per_call": 0, "native_required": False, "case": "boundary"},
        {"id": "invalid", "module": module, "function": "value", "role": "regression",
         "args": [-1], "kwargs": {}, "native_observation_module": module,
         "native_calls_per_call": 0, "native_required": False, "case": "invalid"},
        {"id": "fallback", "module": module, "function": "value", "role": "regression",
         "args": [0], "kwargs": {}, "native_observation_module": module,
         "native_calls_per_call": 0, "native_required": False, "case": "fallback"},
    ]
    plan = {"summary": "Port the profiled value kernel.", "workloads": workloads,
        "opportunities": [{"id": "value-kernel", "module": module, "function": "value",
            "file": "reference/" + hotspot["path"], "line": hotspot["line"],
            "reason": "Profiled Python loop workload.", "workload_ids": ["valid", "boundary"],
            "estimated_runtime_return": 0.5, "estimated_memory_return": 0.0,
            "eligible_inputs": "Integers greater than one.",
            "fallback": "Keep zero, one, negative, and extension-unavailable inputs on Python."}],
        "stop_reason": ""}
    ext_leaf = spec.adapter["extension_import_name"].split(".")[-1]
    rust = f'''use pyo3::prelude::*;

#[pyfunction]
fn compute(n: i64) -> i64 {{
    let mut total = 0i64;
    for i in 0..n {{
        total += (i * 31) % 17;
    }}
    total
}}

#[pymodule]
fn {ext_leaf}(_m: &Bound<'_, PyModule>) -> PyResult<()> {{
    _m.add_function(wrap_pyfunction!(compute, _m)?)?;
    Ok(())
}}
'''
    import_text = (f"try:\n    from . import {ext_leaf} as _native\n"
                   "except ImportError:\n    _native = None\n\n") if spec.adapter["package"] else (
                   f"try:\n    import {spec.adapter['extension_import_name']} as _native\n"
                   "except ImportError:\n    _native = None\n\n")
    source_rel = hotspot["path"]
    candidate_source = "candidate/" + source_rel
    done = {"status": "done", "files_changed": [candidate_source, "candidate/native/src/lib.rs"],
            "deviations": [], "blockers": [], "notes": "Fixture worker completed the declared kernel."}
    approve = {"verdict": "approve", "issues": []}
    client = FakeClient([
        fake_response(("plan", "submit_plan", plan)),
        fake_response(("research-review", "submit_review", approve)),
        fake_response(("rust", "write_file", {"path": "candidate/native/src/lib.rs", "content": rust}),
            ("import", "patch_file", {"path": candidate_source, "old_text": "def value(n):",
                "new_text": import_text + "def value(n):"}),
            ("dispatch", "patch_file", {"path": candidate_source, "old_text": "    total = 0",
                "new_text": "    if _native is not None and n > 1:\n        return _native.compute(n)\n    total = 0"}),
            ("check", "run_cmd", {"command_id": "check"}),
            ("clippy", "run_cmd", {"command_id": "clippy"}),
            ("wheel", "run_cmd", {"command_id": "wheel"}),
            ("tests", "run_cmd", {"command_id": "mapped_tests"})),
        fake_response(("checkpoint-rust", "commit_file", {"path": "candidate/native/src/lib.rs", "message": "Port fixture kernel"}),
                      ("checkpoint-python", "commit_file", {"path": candidate_source, "message": "Wire fixture kernel"}),
                      ("done", "submit_result", done)),
        fake_response(("implementation-review", "submit_review", approve)),
    ])
    store = Store(tmp_path / "state")
    try:
        run_id = create_project_run(spec, store)
        result = asyncio.run(execute_project_run(spec, run_id, client, store, config))
        assert result["state"] == "accepted", result
        assert result["performance"]["passed"]
        assert result["performance"]["native_calls_verified"]
        assert result["review"]["verdict"] == "approve"
        assert result["accepted_commit"]
        assert len(client.requests) == 5
        review_prompt = json.loads(client.requests[-1]["messages"][0]["content"])
        assert "def value(n):" in review_prompt["pristine_reference_source"]
        assert "compare the final diff against the supplied pristine reference source" in review_prompt["review_instructions"]
        review_sessions = [event["payload"]["session"] for event in store.events(run_id)
                           if event["kind"] == "agent_end" and
                           event["payload"].get("session", "").startswith("project-implementation-review-")]
        assert len(review_sessions) == 1
        assert review_sessions[0] != "project-implementation-review-0"
    finally:
        store.close()


def test_configuration_upgrade_invalidates_old_approval(tmp_path, monkeypatch):
    source = project_source(tmp_path)
    controller = tmp_path / "controller"
    spec = prepare_project(str(source), root=controller)
    metadata = Path(spec.root) / "project.json"
    value = json.loads(metadata.read_text())
    value.pop("adapter")
    value.pop("configuration_hash")
    metadata.write_text(json.dumps(value))
    from harness.projects import approve_project_guide
    approve_project_guide(spec.id, "reviewer", controller)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-test")
    upgraded = configure_project(spec.id, root=controller)
    assert upgraded.configuration_hash
    with pytest.raises(ValueError, match="review this project's exact"):
        live_preflight_project(spec.id, controller)


def test_project_acceptance_squashes_only_approved_outputs_and_is_idempotent(tmp_path):
    source = project_source(tmp_path)
    controller = tmp_path / "controller"
    spec = prepare_project(str(source), root=controller)
    approve_project_guide(spec.id, "reviewer", controller)
    task, _ = _prepare_writer_task(spec, "acceptance-fixture")
    source_output = "candidate/demo/__init__.py"
    (task / source_output).write_text("def value(x): return x + 2\n")
    task_git = Git(task)
    task_git.checkpoint(source_output, "Change the fixture function")
    record = json.loads((task / "runs/controller/project-task.json").read_text())
    paths = [source_output, "candidate/native/Cargo.toml", "candidate/native/Cargo.lock",
             "candidate/native/src/lib.rs"]
    integration = Git(Path(spec.root))
    accepted = integration.accept_project(task_git, record["parent_base"],
                                           "acceptance-fixture", paths)
    assert (Path(spec.root) / source_output).read_text() == "def value(x): return x + 2\n"
    assert (Path(spec.root) / "candidate/native/Cargo.toml").is_file()
    assert integration.head() == accepted
    assert integration.accept_project(task_git, record["parent_base"],
                                      "acceptance-fixture", paths) == accepted


def test_adapter_configuration_tampering_is_detected(tmp_path):
    spec = prepare_project(str(project_source(tmp_path)), root=tmp_path / "controller")
    path = Path(spec.root) / "project.json"
    value = json.loads(path.read_text())
    value["adapter"]["package"] = "../escape"
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError):
        load_project(spec.id, root=tmp_path / "controller")


def test_adapter_rejects_executable_configuration(tmp_path):
    from harness.project_adapter import validate_adapter
    source = project_source(tmp_path)
    spec = prepare_project(str(source), root=tmp_path / "controller")
    raw = dict(spec.adapter, commands={"build": "sh -c unsafe"})
    with pytest.raises(ValueError, match="unsupported or executable"):
        validate_adapter(raw, Path(spec.root) / "reference", spec.name, spec.version)


def test_load_project_detects_reference_tampering(tmp_path):
    spec = prepare_project(str(project_source(tmp_path)), root=tmp_path / "controller")
    (Path(spec.root) / "reference/demo/__init__.py").write_text("# changed\n")
    with pytest.raises(ValueError, match="pinned reference source changed"):
        load_project(spec.id, root=tmp_path / "controller")


def test_workload_validation_and_stable_hash():
    value = {"schema_version": 1, "workloads": [{"id": "common", "module": "demo",
        "function": "value", "role": "primary", "args": [2], "kwargs": {}}]}
    assert workload_hash(value) == workload_hash(json.loads(json.dumps(value)))
    with pytest.raises(ValueError, match="at least one public-API workload"):
        validate_workloads({"schema_version": 1, "workloads": []})


def test_rank_hotspots_keeps_full_inventory_and_stops_below_five_percent():
    report = {"hotspots": [{"path": f"demo/{i}.py", "line": 1, "function": str(i),
                            "cumulative_seconds": 1} for i in range(10)], "allocation_sites": []}
    result = rank_hotspots(report)
    assert len(result["opportunities"]) == 10
    assert result["stop"]


def test_paired_gate_needs_confidence_supported_five_percent_gain():
    workloads = {"schema_version": 1, "workloads": [{"id": "api", "module": "demo",
        "function": "value", "role": "primary", "args": [], "kwargs": {}}]}
    before = {"workloads": workloads, "results": [{"id": "api", "samples_ns": [100] * 9,
        "peak_rss_bytes": 1000, "peak_rss_samples": [1000] * 9}]}
    slight = {"workloads": workloads, "results": [{"id": "api", "samples_ns": [98] * 9,
        "peak_rss_bytes": 1000, "peak_rss_samples": [1000] * 9}]}
    good = {"workloads": workloads, "results": [{"id": "api", "samples_ns": [90] * 9,
        "peak_rss_bytes": 900, "peak_rss_samples": [900] * 9}]}
    assert not paired_compare(before, slight)["passed"]
    accepted = paired_compare(before, good)
    assert accepted["passed"]
    assert accepted["cases"][0]["memory_improvement_ci95"][0] <= accepted["cases"][0]["memory_improvement_ci95"][1]
    assert accepted["policy"]["gate_metric"] == "runtime"


def test_process_peak_rss_is_diagnostic_not_a_workload_gate():
    workloads = {"schema_version": 1, "workloads": [{"id": "api", "module": "demo",
        "function": "value", "role": "primary", "args": [], "kwargs": {}}]}
    before = {"workloads": workloads, "results": [{"id": "api", "samples_ns": [100] * 9,
        "peak_rss_bytes": 28_000_000, "peak_rss_samples": [28_000_000] * 9}]}
    candidate = {"workloads": workloads, "results": [{"id": "api", "samples_ns": [100] * 9,
        "peak_rss_bytes": 17_000_000, "peak_rss_samples": [17_000_000] * 9}]}
    report = paired_compare(before, candidate)
    assert not report["passed"]
    assert not report["accepted_metrics"]
    assert report["policy"]["peak_rss_status"].startswith("process-level diagnostic")


def test_construct_worker_branch_is_scaffolded_and_resumable(tmp_path):
    source = tmp_path / "construct"
    package = source / "construct"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("def value(x):\n    return x + 1\n")
    tests = source / "tests"
    tests.mkdir()
    (tests / "test_value.py").write_text("def test_value():\n    from construct import value\n    assert value(1) == 2\n")
    (source / "pyproject.toml").write_text('[project]\nname = "construct"\nversion = "1.0"\n')
    controller = tmp_path / "controller"
    spec = prepare_project(str(source), root=controller)
    approve_project_guide(spec.id, "test", controller)

    task, writer_base = _prepare_writer_task(spec, "offline-test")
    assert (task / "candidate/native/Cargo.toml").is_file()
    assert (task / "candidate/native/Cargo.lock").is_file()
    assert (task / "candidate/native/src/lib.rs").is_file()
    assert Git(task).head() == writer_base
    assert Git(task).changed(writer_base) == []

    resumed_task, resumed_base = _prepare_writer_task(spec, "offline-test")
    assert resumed_task == task
    assert resumed_base == writer_base
    assert Git(task).changed(writer_base) == []


def test_benchmark_records_native_calls_for_every_timed_sample(tmp_path, monkeypatch):
    calls = SimpleNamespace(value=0)
    module = ModuleType("fake_native_project")
    module._native = SimpleNamespace(fast_call_count=lambda: calls.value)

    def accelerated(value):
        calls.value += 1
        return value + 1

    module.value = accelerated
    monkeypatch.setitem(sys.modules, module.__name__, module)
    manifest = tmp_path / "workload.json"
    manifest.write_text(json.dumps({"schema_version": 1, "workloads": [{
        "id": "api", "module": module.__name__, "function": "value",
        "role": "primary", "args": [1], "kwargs": {}}]}))
    record = run_manifest(manifest)["results"][0]
    assert record["native_timed_calls"]["delta"] == 9
    assert record["native_timed_calls"]["expected"] == 9


def test_benchmark_snapshots_nested_bytearray_results(tmp_path, monkeypatch):
    module = ModuleType("fake_segno_project")
    Code = __import__("collections").namedtuple("Code", "matrix version")
    module.make = lambda: Code((bytearray([0, 1, 0]), bytearray([1, 0, 1])), 1)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    manifest = tmp_path / "bytearray-workload.json"
    manifest.write_text(json.dumps({"schema_version": 1, "workloads": [{
        "id": "matrix", "module": module.__name__, "function": "make",
        "role": "primary", "args": [], "kwargs": {}}]}))

    result = run_manifest(manifest)["results"][0]["result"]
    assert result["status"] == "return"
    matrix = result["value"]["value"][0]["value"]
    assert matrix == [
        {"type": "builtins.bytearray", "value": "AAEA"},
        {"type": "builtins.bytearray", "value": "AQAB"},
    ]
    assert snapshot(bytearray([0, 255])) == {"type": "builtins.bytearray", "value": "AP8="}


def test_native_observer_finds_a_configured_top_level_extension(tmp_path, monkeypatch):
    observation = ModuleType("demo")
    extension_name = "_demo_portlab_native"
    extension = ModuleType(extension_name)
    extension.__file__ = str(tmp_path / (extension_name + sysconfig.get_config_var("EXT_SUFFIX")))
    monkeypatch.setitem(sys.modules, extension_name, extension)
    monkeypatch.setenv("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME", extension_name)
    assert native_extension_names(observation) == {extension_name}


def test_workloads_support_bytes_tuple_projection_and_multi_call_provenance():
    manifest = {"schema_version": 1, "workloads": [{"id": "encoded", "module": "demo",
        "function": "value", "role": "primary", "args": [{"$portlab": "tuple", "items": [
            {"$portlab": "bytes", "base64": "YQ=="}]}], "kwargs": {},
        "native_observation_module": "demo.native.deep", "native_calls_per_call": 2,
        "native_required": True, "projection": [{"index": 0}]}]}
    value = validate_workloads(manifest)
    assert value["workloads"][0]["native_calls_per_call"] == 2
    assert value["workloads"][0]["case"] == "valid"
    fallback_manifest = {"schema_version": 1, "workloads": [{
        "id": "valid", "module": "demo", "function": "value", "role": "primary",
        "args": [], "kwargs": {}}, {"id": "fallback", "module": "demo", "function": "value",
        "role": "regression", "args": [], "kwargs": {}, "native_calls_per_call": 0,
        "native_required": False, "case": "fallback"}]}
    fallback = validate_workloads(fallback_manifest)
    assert fallback["workloads"][1]["case"] == "fallback"
    with pytest.raises(ValueError, match="fallback workloads"):
        validate_workloads({"schema_version": 1, "workloads": [{**fallback["workloads"][1],
            "native_required": True}]})
    with pytest.raises(ValueError, match="projection"):
        validate_workloads({"schema_version": 1, "workloads": [{**manifest["workloads"][0],
            "projection": [{"call": "unsupported"}]}]})


def test_safe_wheel_installer_checks_record_layout_and_interpreter(tmp_path):
    from packaging.tags import sys_tags
    tag = str(next(iter(sys_tags())))
    wheel = tmp_path / f"demo-1.0-{tag}.whl"
    adapter = {"package": "demo", "module_file": None,
               "extension_import_name": "demo._portlab_native",
               "distribution": {"name": "demo", "version": "1.0"}}
    suffix = sysconfig.get_config_var("EXT_SUFFIX")
    entries = {
        "demo/__init__.py": b"value = 1\n",
        f"demo/_portlab_native{suffix}": b"fake native extension",
        "demo-1.0.dist-info/METADATA": b"Metadata-Version: 2.1\nName: demo\nVersion: 1.0\n",
        "demo-1.0.dist-info/WHEEL": f"Wheel-Version: 1.0\nTag: {tag}\n".encode(),
    }
    record = io.StringIO()
    writer = csv.writer(record, lineterminator="\n")
    for name, content in entries.items():
        digest = "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode().rstrip("=")
        writer.writerow((name, digest, len(content)))
    writer.writerow(("demo-1.0.dist-info/RECORD", "", ""))
    entries["demo-1.0.dist-info/RECORD"] = record.getvalue().encode()
    import zipfile
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    site = tmp_path / "site"
    result = install_wheel(wheel, site, adapter)
    assert result["installer"] == "portlab-wheel-installer-v1"
    assert (site / "demo/__init__.py").is_file()
    assert (site / f"demo/_portlab_native{suffix}").is_file()
