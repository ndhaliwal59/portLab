"""Discovery spends evidence work once and resumes only matching complete cases."""

import json
import random
import sys
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from harness import project_checks as workflow_checks
from harness import project_profiling as workflow_profiling
from harness import project_review as workflow_review
from harness import project_writer as workflow_writer
from harness import project_analysis, project_benchmark


@pytest.fixture
def runner(tmp_path, monkeypatch):
    root = tmp_path / "project"
    bundle = root / "runs/bundle"
    bundle.mkdir(parents=True)
    controller = tmp_path / "controller"
    spy = controller / ".toolchain/py-spy/py-spy"
    spy.parent.mkdir(parents=True)
    spy.write_bytes(b"fake sampler")
    monkeypatch.setattr(project_analysis, "ROOT", controller)
    state = SimpleNamespace(commands=[], profilers=0, fail_case=None, spy_counts=[],
                            spy_process_samples=[], record_capture_counts=True,
                            active=0, max_active=0, lock=threading.Lock())

    class Sandbox:
        def run(self, command, **kwargs):
            with state.lock:
                state.commands.append(command)
                state.active += 1
                state.max_active = max(state.max_active, state.active)
            time.sleep(0.01)
            workload = json.loads(Path(command[command.index("--workload-file") + 1]).read_text())["workloads"][0]
            if workload["id"] == state.fail_case:
                state.fail_case = None
                with state.lock:
                    state.active -= 1
                raise RuntimeError("simulated interruption")
            row = {"id": workload["id"], "role": workload["role"],
                "result": {"status": "return", "value": workload["args"]},
                "samples_ns": [250000], "peak_rss_bytes": 4096,
                "native_timed_calls": {}, "benchmark_launch_seconds": 0.2,
                "timing_batch_size": 1, "timing_calibration_seconds": 2.0,
                "timing_target_met": True}
            if "--profile" in command:
                row["profile"] = {"hotspots": [], "profiled_wall_seconds": 0.01}
            if "--discovery-profile" in command:
                row["discovery_profile"] = {"complete": True, "calls": {},
                    "arguments": {}, "returns": {}, "edges": [],
                    "entry_roots": {"library.py::loop:3": 4}}
            if "--py-spy-output" in command:
                count = state.spy_counts.pop(0) if state.spy_counts else 1000
                process = (state.spy_process_samples.pop(0)
                           if state.spy_process_samples else count)
                output = Path(command[command.index("--py-spy-output") + 1])
                lines = [f"bench.py:discovery_timed_region;loop (library.py:3) {count}"]
                if process > count:
                    lines.append(f"setup (library.py:1) {process - count}")
                    if state.record_capture_counts:
                        Path(str(output) + ".counts.json").write_text(json.dumps(
                            {"api_invocations": {workload["id"]: 8}}))
                output.write_bytes(("\n".join(lines) + "\n").encode())
            if "--discovery-capture-only" in command:
                with state.lock:
                    state.active -= 1
                return SimpleNamespace(returncode=0, output="")
            Path(command[command.index("--result-file") + 1]).write_text(json.dumps({"results": [row]}))
            with state.lock:
                state.active -= 1
            return SimpleNamespace(returncode=0, output="")

    class Profiler:
        def __init__(self, spec, extra_readable=()):
            state.profilers += 1
            self.scratch = root / "runs/project-sandbox"
            self.scratch.mkdir(parents=True, exist_ok=True)
            self.sandbox, self.timeout, self.output_chars = Sandbox(), 1, 1000

    monkeypatch.setattr(project_analysis, "ProjectProfiler", Profiler)
    spec = SimpleNamespace(root=root, adapter={"extension_import_name": "demo._native"}, environment_lock={})

    def execute(ids=("first",), identity="source-v1", **kwargs):
        # These tests exercise individual measurements and checkpoint recovery.
        # Parallel dispatch has its own worker and checkpoint layout.
        kwargs.setdefault("parallel_workers", 1)
        manifest = {"schema_version": 1, "workloads": [{"id": name, "module": "demo",
            "function": "value", "args": [name], "kwargs": {}, "role": "primary",
            "native_required": False} for name in ids]}
        path = bundle / "frozen-workloads.json"
        path.write_text(json.dumps(manifest))
        samples = kwargs.pop("samples", 5)
        profile = kwargs.pop("profile", True)
        discovery_profile = kwargs.pop("discovery_profile", True)
        attribution_retry = kwargs.pop("attribution_retry", 0)
        return project_analysis.execute_workloads(spec, manifest, "reference", samples=samples,
            package_root_override=root / "installed", timing_mode="discovery", profile=profile,
            checkpoint_dir=root / "checkpoints",
            checkpoint_identity={"source_hash": identity, "attribution_retry": attribution_retry},
            discovery_profile=discovery_profile,
            **kwargs)

    state.execute, state.root, state.spec = execute, root, spec
    return state


def test_five_timings_one_trace_and_two_independent_sampler_captures(runner):
    row = runner.execute()["results"][0]
    assert len(runner.commands) == 5
    assert [i for i, cmd in enumerate(runner.commands) if "--discovery-profile" in cmd] == [0]
    assert [i for i, cmd in enumerate(runner.commands) if "--profile" in cmd] == [0]
    assert [i for i, cmd in enumerate(runner.commands) if "--py-spy" in cmd] == [0, 4]
    assert len(row["samples_ns"]) == 5
    spy = row["discovery_profile"]["py_spy"]
    assert spy["complete"] is True
    assert len(spy["repetitions"]) == 2
    assert all(record["sample_count"] >= 1000 for record in spy["repetitions"])


def test_short_capture_retries_without_repeating_successful_timing(runner):
    runner.spy_counts = [999, 1000, 1000]
    row = runner.execute()["results"][0]
    retries = [cmd for cmd in runner.commands if "--discovery-capture-only" in cmd]
    assert len(retries) == 1
    assert len(runner.commands) == 6
    assert all(flag not in retries[0] for flag in
               ("--result-file", "--profile", "--discovery-profile"))
    assert len(row["samples_ns"]) == 5
    assert row["discovery_profile"]["py_spy"]["durations_seconds"] == [4.1, 2.1]
    assert row["discovery_profile"]["py_spy"]["complete"] is True


def test_retries_do_not_combine_incomplete_captures(runner):
    runner.spy_counts = [999, 999]
    with pytest.raises(RuntimeError, match="999/1000 target samples after 2 attempts"):
        runner.execute()
    assert len(runner.commands) == 2
    assert sum("--result-file" in cmd for cmd in runner.commands) == 1
    assert not list((runner.root / "checkpoints").glob("*.json"))


def test_quick_capture_extends_window_for_low_library_sample_share(runner):
    runner.spy_counts = [19, 78, 170]
    row = runner.execute(samples=1, discovery_tier="quick")["results"][0]
    assert [cmd[cmd.index("--discovery-sample-seconds") + 1]
            for cmd in runner.commands] == ["0.5", "2.1", "8.1"]
    assert sum("--result-file" in cmd for cmd in runner.commands) == 1
    assert sum("--discovery-profile" in cmd for cmd in runner.commands) == 1
    spy = row["discovery_profile"]["py_spy"]
    assert spy["complete"] is True
    assert spy["repetitions"][0]["sample_count"] == 170


def test_quick_capture_still_requires_one_complete_bounded_capture(runner):
    runner.spy_counts = [19, 78, 99]
    with pytest.raises(RuntimeError, match="99/100 target samples after 3 attempts"):
        runner.execute(samples=1, discovery_tier="quick")
    assert len(runner.commands) == 3
    assert not list((runner.root / "checkpoints").glob("*.json"))


def test_quick_capture_accepts_setup_dominated_region(runner):
    runner.spy_counts = [2, 9, 15]
    runner.spy_process_samples = [400, 2000, 4300]
    row = runner.execute(samples=1, discovery_tier="quick")["results"][0]
    assert [command[command.index("--discovery-sample-seconds") + 1]
            for command in runner.commands] == ["0.5", "2.1", "8.1"]
    repetition = row["discovery_profile"]["py_spy"]["repetitions"][0]
    assert row["discovery_profile"]["py_spy"]["complete"] is True
    assert repetition["sample_count"] == 15
    assert repetition["sparse_region"] is True
    assert repetition["complete"] is True
    assert list((runner.root / "checkpoints").glob("*.json"))
    runner.execute(samples=1, discovery_tier="quick")
    assert len(runner.commands) == 3


def test_full_rate_capture_without_api_calls_is_still_incomplete(runner):
    runner.spy_counts = [15, 15, 15]
    runner.spy_process_samples = [4300, 4300, 4300]
    runner.record_capture_counts = False
    with pytest.raises(RuntimeError, match="15/100 target samples after 3 attempts"):
        runner.execute(samples=1, discovery_tier="quick")
    assert not list((runner.root / "checkpoints").glob("*.json"))


@pytest.mark.skipif(not hasattr(sys, "monitoring"), reason="requires CPython monitoring")
@pytest.mark.parametrize("raises", [False, True])
def test_monitoring_is_removed_before_unprofiled_measurements(tmp_path, monkeypatch, raises):
    module = ModuleType("monitor_cleanup_fixture")
    module.__file__ = str(tmp_path / "fixture.py")
    exec(compile("def child(value):\n    return value + 1\n"
                 "def workload(raises):\n    value = child(1)\n"
                 "    if raises:\n        raise ValueError('expected')\n"
                 "    return value\n", module.__file__, "exec"), module.__dict__)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monitoring = sys.monitoring
    tool = next(index for index in range(6) if monitoring.get_tool(index) is None)
    if raises:
        with pytest.raises(ValueError, match="expected"):
            project_benchmark.monitor_discovery_call(lambda: module.workload(True), tmp_path)
    else:
        result, evidence = project_benchmark.monitor_discovery_call(
            lambda: module.workload(False), tmp_path)
        assert result == 2
        assert evidence["complete"] is True
        assert len(evidence["calls"]) == 2
    assert monitoring.get_tool(tool) is None
    assert monitoring.get_events(tool) == monitoring.events.NO_EVENTS
    for function in (module.child, module.workload):
        assert monitoring.get_local_events(tool, function.__code__) == monitoring.events.NO_EVENTS
    monitoring.use_tool_id(tool, "cleanup-check")
    try:
        for event in (monitoring.events.PY_START, monitoring.events.PY_RETURN):
            assert monitoring.register_callback(tool, event, None) is None
    finally:
        monitoring.free_tool_id(tool)


def test_capture_only_cli_skips_measurement_and_preserves_result(tmp_path, monkeypatch):
    result = tmp_path / "result.json"
    result.write_text('{"timing": "already collected"}')
    captures = []
    monkeypatch.setattr(project_benchmark, "sample_discovery_with_py_spy",
                        lambda *args: captures.append(args))
    monkeypatch.setattr(project_benchmark, "pin_benchmark_process", lambda: {})
    monkeypatch.setattr(project_benchmark, "run_manifest",
                        lambda *args, **kwargs: pytest.fail("capture retry repeated measurement"))
    assert project_benchmark.main(["--package-root", str(tmp_path),
        "--workload-file", str(tmp_path / "workloads.json"), "--mode", "discovery",
        "--discovery-capture-only", "--py-spy", "/fake/py-spy",
        "--py-spy-output", str(tmp_path / "capture.raw"),
        "--discovery-sample-seconds", "4.1", "--result-file", str(result)]) == 0
    assert len(captures) == 1
    assert captures[0][-1] == 4.1
    assert result.read_text() == '{"timing": "already collected"}'


def test_resume_skips_finished_cases_and_invalidates_on_identity_change(runner):
    runner.fail_case = "second"
    with pytest.raises(RuntimeError, match="interruption"):
        runner.execute(("first", "second"))
    assert len(runner.commands) == 6
    assert len(list((runner.root / "checkpoints").glob("*.json"))) == 1
    resumed = runner.execute(("first", "second"))
    assert len(runner.commands) == 11
    assert len(resumed["results"]) == 2
    profilers = runner.profilers
    assert runner.execute(("first", "second")) == resumed
    assert len(runner.commands) == 11
    assert runner.profilers == profilers
    runner.execute(("first", "second"), identity="source-v2")
    assert len(runner.commands) == 21


def test_incomplete_or_corrupt_checkpoints_are_remeasured(runner):
    runner.execute()
    path = next((runner.root / "checkpoints").glob("*.json"))
    record = json.loads(path.read_text())
    record["result"]["discovery_profile"]["py_spy"]["repetitions"][0]["sample_count"] = 999
    path.write_text(json.dumps(record))
    runner.execute()
    assert len(runner.commands) == 10
    path.write_text("[")
    runner.execute()
    assert len(runner.commands) == 15


def test_discovery_checkpoints_cannot_be_used_for_acceptance(runner):
    runner.execute()
    manifest = json.loads((runner.root / "runs/bundle/frozen-workloads.json").read_text())
    with pytest.raises(ValueError, match="reference discovery"):
        project_analysis.execute_workloads(runner.spec, manifest, samples=9,
            checkpoint_dir=runner.root / "checkpoints", checkpoint_identity={})
    result = project_analysis.execute_workloads(runner.spec, manifest, samples=9,
        package_root_override=runner.root / "installed")
    assert len(result["results"][0]["samples_ns"]) == 9
    assert all("--py-spy" not in cmd and "--discovery-profile" not in cmd
               for cmd in runner.commands[-9:])


def test_attribution_retry_preserves_both_raw_sampler_captures(runner):
    initial = runner.execute()["results"][0]["discovery_profile"]["py_spy"]
    retry = runner.execute(attribution_retry=1)["results"][0]["discovery_profile"]["py_spy"]
    initial_capture = initial["repetitions"][0]
    retry_capture = retry["repetitions"][0]
    assert initial_capture["raw_capture_artifact"] != retry_capture["raw_capture_artifact"]
    for capture in (initial_capture, retry_capture):
        artifact = runner.root / capture["raw_capture_artifact"]
        assert artifact.is_file()
        assert __import__("hashlib").sha256(artifact.read_bytes()).hexdigest() == capture["sha256"]


def test_workflow_recovers_checkpoints_and_rejects_a_different_host(runner, monkeypatch):
    from harness import project_workflow, project_workloads
    runner.spec.source_hash = "source"
    runner.spec.configuration_hash = "configuration"
    manifest = {"schema_version": 1, "workloads": [{"id": "one", "module": "demo",
        "function": "value", "args": ["one"], "kwargs": {}, "role": "primary",
        "native_required": False}]}
    monkeypatch.setattr(project_workloads, "derive_discovery_workloads", lambda spec: {
        "manifest": manifest, "provenance": [{"id": "one", "importance_weight": 1,
            "source": "tests/test_value.py", "source_kind": "selected-test"}],
        "unavailable_sources": []})
    monkeypatch.setattr(workflow_writer, "ROOT", project_analysis.ROOT)
    monkeypatch.setattr(workflow_checks, "ROOT", project_analysis.ROOT)
    monkeypatch.setattr(workflow_profiling, "ROOT", project_analysis.ROOT)
    monkeypatch.setattr(workflow_review, "ROOT", project_analysis.ROOT)
    monkeypatch.setattr(project_workflow, "ROOT", project_analysis.ROOT)
    monkeypatch.setattr(workflow_checks, "_reference_baseline_for_attribution", lambda *args: (
        {"result": {"passed": True}}, runner.root / "installed", {"sha256": "wheel"}))
    monkeypatch.setattr(workflow_profiling, "_discovery_measurement_host", lambda: "host-one")
    first = workflow_profiling._profile_discovery_workloads(runner.spec, {})
    assert first["complete"] is True
    assert first["execution_policy"]["version"] == "uniform-quick-discovery-v1"
    assert first["execution_policy"]["py_spy_repetitions"] == 1
    assert first["profiling_coverage"]["workloads_quick"] == 1
    assert len(runner.commands) == 3  # two reference observations, one discovery process
    assert all(command[command.index("--mode") + 1] == "smoke" for command in runner.commands[:2])
    command = runner.commands[-1]
    assert command[command.index("--discovery-tier") + 1] == "quick"
    assert command[command.index("--discovery-sample-seconds") + 1] == "0.5"
    assert "--profile" in command and "--discovery-profile" in command
    (runner.root / "runs/bundle/discovery-profile.json").unlink()
    resumed = workflow_profiling._profile_discovery_workloads(runner.spec, {})
    assert resumed == first
    assert len(runner.commands) == 3
    monkeypatch.setattr(workflow_profiling, "_discovery_measurement_host", lambda: "host-two")
    workflow_profiling._profile_discovery_workloads(runner.spec, {})
    assert len(runner.commands) == 4


def test_discovery_times_without_an_unsampled_profile_loop(tmp_path, monkeypatch):
    module = ModuleType("seeded_discovery_fixture")
    module.value = lambda: random.random()
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.delenv("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME", raising=False)

    class Timer:
        def __init__(self, *args):
            pass

        def timeit(self, **kwargs):
            return project_benchmark.MIN_TIMING_CALIBRATION_SECONDS

    monkeypatch.setattr(project_benchmark.timeit, "Timer", Timer)
    monkeypatch.setattr(project_benchmark, "monitor_discovery_call",
                        lambda call, root: (call(), {"complete": True}))
    def unsampled(*args):
        pytest.fail("run_manifest must not execute an unsampled profiling window")
    monkeypatch.setattr(project_benchmark, "discovery_timed_region", unsampled)
    path = tmp_path / "workloads.json"
    path.write_text(json.dumps({"schema_version": 1, "workloads": [{"id": "one",
        "module": module.__name__, "function": "value", "args": [], "kwargs": {},
        "role": "primary", "native_required": False}]}))
    traced = project_benchmark.run_manifest(path, mode="discovery", discovery_profile=True)
    untraced = project_benchmark.run_manifest(path, mode="discovery")
    assert traced["results"][0]["result"] == untraced["results"][0]["result"]
    assert traced["results"][0]["timing_calibration_seconds"] == 0.25
    assert traced["results"][0]["timing_target_met"] is True
    windows = []
    monkeypatch.setattr(project_benchmark, "discovery_timed_region", lambda *args: windows.append(args))
    project_benchmark.run_discovery_sample(path)
    assert len(windows) == 1


def test_uniform_quick_discovery_uses_one_timing_sample_and_a_20ms_floor(tmp_path, monkeypatch):
    module = ModuleType("quick_discovery_fixture")
    module.value = lambda: 1
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.delenv("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME", raising=False)

    class Timer:
        def __init__(self, *args):
            pass

        def timeit(self, **kwargs):
            return 0.02

    monkeypatch.setattr(project_benchmark.timeit, "Timer", Timer)
    monkeypatch.setattr(project_benchmark, "monitor_discovery_call",
                        lambda call, root: (call(), {"complete": True}))
    path = tmp_path / "workloads.json"
    path.write_text(json.dumps({"schema_version": 1, "workloads": [{"id": "one",
        "module": module.__name__, "function": "value", "args": [], "kwargs": {},
        "role": "primary", "native_required": False}]}))
    row = project_benchmark.run_manifest(path, mode="discovery", discovery_profile=True,
        discovery_tier="quick", batch_size_hint=64)["results"][0]
    assert row["discovery_tier"] == "quick"
    assert row["timing_calibration_seconds"] == 0.02
    assert row["timing_target_met"] is True
    assert row["timing_batch_size"] == 64
    assert row["timing_api_invocations"] == 64
    assert row["api_invocation_counts"]["calibration"] == 64
    assert row["api_invocation_counts"]["timed"] == 64

    capture_counts = tmp_path / "capture-counts.json"
    monkeypatch.setattr(project_benchmark, "discovery_timed_region",
                        lambda run_batch, states, seconds: run_batch(states))
    project_benchmark.run_discovery_sample(path, 0.5, capture_counts)
    assert json.loads(capture_counts.read_text())["api_invocations"] == {"one": 1}


def test_parallel_workers_pull_from_shared_queue_and_keep_manifest_order(runner, monkeypatch):
    monkeypatch.setattr(project_analysis.os, "sched_getaffinity", lambda _pid: {0, 1, 2}, raising=False)
    result = runner.execute(("one", "two", "three", "four"), samples=1,
        discovery_tier="quick", parallel_workers=2)
    assert [row["id"] for row in result["results"]] == ["one", "two", "three", "four"]
    assert runner.max_active == 2
    assert sum("--result-file" in command for command in runner.commands) == 4
    assert any("--batch-size-hint" in command for command in runner.commands)
