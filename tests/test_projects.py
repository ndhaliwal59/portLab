import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest

from harness.project_analysis import paired_compare, rank_hotspots, validate_workloads, workload_hash
from harness.projects import approve_project_guide, load_project, prepare_project
from harness.git import Git
from harness.project_workflow import _prepare_writer_task
from harness.project_benchmark import run_manifest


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
