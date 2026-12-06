"""Offline cold/warm contracts exercise real C entries without a native build."""
import copy
import json
import math
import sys
from types import ModuleType, SimpleNamespace

import pytest

from harness import cumulative, project_analysis, project_benchmark, project_checks


ENTRIES = ["math.sqrt", "math.ceil", "math.fabs"]


@pytest.mark.parametrize("multiplier", [0, 2, 4])
def test_overlapping_or_missing_fast_counter_is_rejected_before_review(lazy_fixture, monkeypatch, multiplier):
    measure, state, _ = lazy_fixture
    monkeypatch.setattr(project_benchmark, "native_call_count", lambda: state.counter * multiplier)
    manifest, reference, candidate, raw, _ = measure()
    assert raw["native_timed_calls"]["delta"] == 4
    assert raw["native_timed_calls"]["counter_delta"] == 4 * multiplier
    gate, counts, error = cumulative._observed_boundary(candidate, reference, manifest, ENTRIES, [], "math")
    assert error is None and counts == {"iana": 4}
    assert not gate["passed"] and not gate["native_calls_verified"]
    failures = [row for row in gate["native_call_diagnostics"] if row["code"] == "native-counter-entry-mismatch"]
    assert [row["phase"] for row in failures] == ["warm-1", "warm-2"]
    assert all(row["profiled_entries"] == 4 and row["counter_delta"] == 4 * multiplier for row in failures)


@pytest.fixture
def lazy_fixture(tmp_path, monkeypatch):
    module = ModuleType("cold_warm_fixture")
    state = SimpleNamespace(initialized=False, native=False, counter=0)
    fresh_states = []

    def query():
        if state.native:
            marker = sys._portlab_route_marker
            marker("native_entry", "iana")
            if not state.initialized:
                for _ in range(1126):
                    math.sqrt(4)
                    state.counter += 1
                math.ceil(1.5)
                state.counter += 1
                state.initialized = True
            for _ in range(4):
                math.fabs(-1)
                state.counter += 1
            marker("native_used", "iana")
        return 7

    def setup():
        if state.native:
            math.sqrt(4)
            state.counter += 1
        value = []
        fresh_states.append(value)
        return value

    def run(value):
        value.append(query())
        return value

    def generated():
        yield query()

    module.query, module.setup, module.run = query, setup, run
    module.observe = lambda result, value: result
    module.generated = generated
    monkeypatch.setitem(sys.modules, module.__name__, module)
    # math provides genuine C calls observed by sys.setprofile; only their
    # classification as the fixture's extension is substituted.
    monkeypatch.setattr(project_benchmark, "native_extension_names", lambda _: {"math"} if state.native else set())
    monkeypatch.setattr(project_benchmark, "native_call_count", lambda: state.counter)
    path = tmp_path / "workloads.json"

    def measure(shape="direct"):
        item = {"id": "iana", "module": module.__name__, "function": "query", "role": "primary",
                "native_required": True, "native_calls_per_call": 1, "args": [], "kwargs": {}}
        if shape == "scenario":
            item["scenario"] = {"module": module.__name__, "setup": "setup", "run": "run", "observe": "observe"}
        elif shape == "generator":
            item.update(function="generated", consume_result=True)
        elif shape == "projection":
            item["projection"] = [{"attribute": "value"}]
        manifest = {"schema_version": 1, "workloads": [item]}
        path.write_text(json.dumps(manifest))
        state.native = False
        reference = project_benchmark.run_manifest(path, mode="smoke", reference_baseline=True)["results"][0]
        state.native = True
        state.initialized, state.counter = False, 0
        candidate = project_benchmark.run_manifest(path, mode="smoke")["results"][0]

        def aggregate(row):
            return {"results": [{**row, "native_timed_calls": [row["native_timed_calls"]],
                "route_observations": [row["route_observation"]],
                "smoke_observations": [row["smoke_observations"]]}]}
        return manifest, aggregate(reference), aggregate(candidate), candidate, path
    return measure, state, fresh_states


@pytest.mark.parametrize("shape", ["direct", "scenario", "generator"])
def test_lazy_initialization_never_becomes_the_recurring_timing_contract(lazy_fixture, shape):
    measure, state, fresh_states = lazy_fixture
    manifest, reference, candidate, raw, path = measure(shape)
    probes = raw["smoke_observations"]
    assert [p["native_timed_calls"]["delta"] for p in probes] == [1131, 4, 4]
    assert probes[0]["native_timed_calls"]["symbols"] == {"math.sqrt": 1126, "math.ceil": 1, "math.fabs": 4}
    assert raw["native_timed_calls"]["symbols"] == {"math.fabs": 4}
    assert raw["samples_ns"] == [] and raw["timing_api_invocations"] == 0
    assert raw["api_invocation_counts"]["outcome_observation"] == 3
    gate, counts, error = cumulative._observed_boundary(candidate, reference, manifest, ENTRIES,
        [{"id": "iana", "native_entry_points": ENTRIES}], "math", targets={"iana"})
    assert error is None and gate["passed"], gate
    assert counts == {"iana": 4}
    assert gate["initial_native_timed_calls"]["iana"][0]["delta"] == 1131
    assert gate["observed_native_entry_points"] == sorted(ENTRIES)
    # Fresh final processes initialize during their outcome observation, then
    # calibration and timed batches must match the independently frozen count.
    measured = project_checks._manifest_with_native_call_counts(manifest, counts)
    path.write_text(json.dumps(measured))
    state.initialized, state.counter = False, 0
    final = project_benchmark.run_manifest(path, mode="final", minimum_batch_seconds=.001)["results"][0]
    calls = final["native_timed_calls"]
    assert calls["observed_calls_per_invocation"] == 4 and calls["delta"] == calls["expected"] == 36
    assert project_checks._native_timing_evidence_verified({"iana": [calls] * 405}, measured, 405,
        native_entry_points=ENTRIES, extension_import_name="math")
    broken = {**calls, "delta": 27, "observed_calls_per_invocation": 3}
    assert not project_checks._native_timing_evidence_verified({"iana": [calls] * 404 + [broken]}, measured, 405,
        native_entry_points=ENTRIES, extension_import_name="math")
    if shape == "scenario":
        assert len(fresh_states) >= 6 and all(len(value) <= 1 for value in fresh_states)


@pytest.mark.parametrize("fault", ["initial_output", "warm_output", "unstable_count", "initial_route", "warm_route",
                                  "missing_probe", "no_recurring_native", "undeclared_setup", "fallback"])
def test_cold_warm_accounting_does_not_relax_acceptance(lazy_fixture, fault):
    measure, _, _ = lazy_fixture
    manifest, reference, candidate, _, _ = measure()
    candidate = copy.deepcopy(candidate)
    row = candidate["results"][0]
    probes = row["smoke_observations"][0]
    entries = ENTRIES
    if fault == "initial_output":
        probes[0]["result"]["value"] = {"type": "builtins.int", "value": 99}
    elif fault == "warm_output":
        probes[1]["result"]["value"] = {"type": "builtins.int", "value": 99}
    elif fault == "unstable_count":
        probes[1]["native_timed_calls"].update(delta=5, observed_calls_per_invocation=5)
    elif fault in {"initial_route", "warm_route"}:
        probes[0 if fault == "initial_route" else 1]["route_observation"]["marker_events"] = []
    elif fault == "missing_probe":
        probes.pop(1)
        with pytest.raises(ValueError, match="incomplete cold/warm"):
            cumulative._observed_boundary(candidate, reference, manifest, entries, [], "math")
        return
    elif fault == "no_recurring_native":
        for probe in probes[1:]:
            probe["native_timed_calls"].update(delta=0, observed_calls_per_invocation=0, symbols={})
    elif fault == "undeclared_setup":
        entries = ["math.fabs"]
    else:
        manifest["workloads"][0].update(native_required=False, native_calls_per_call=0, case="fallback")
    row["native_timed_calls"] = [copy.deepcopy(probes[-1]["native_timed_calls"])]
    row["route_observations"] = [copy.deepcopy(probes[-1]["route_observation"])]
    row["result"] = copy.deepcopy(probes[0]["result"])
    gate, _, error = cumulative._observed_boundary(candidate, reference, manifest, entries, [], "math", targets={"iana"})
    assert error or not gate["passed"], gate
    if fault == "unstable_count":
        assert any(row.get("phase") == "warm-1" for row in gate["native_call_diagnostics"])


def test_public_phase_state_is_compared_against_reference_instead_of_forced_constant(lazy_fixture):
    measure, _, _ = lazy_fixture
    manifest, reference, candidate, _, _ = measure()
    for evidence in (reference, candidate):
        probes = evidence["results"][0]["smoke_observations"][0]
        for index, probe in enumerate(probes):
            probe["result"] = {"status": "return", "value": index}
        evidence["results"][0]["result"] = probes[0]["result"]
    gate, _, error = cumulative._observed_boundary(candidate, reference, manifest, ENTRIES, [], "math")
    assert error is None and gate["passed"], gate


def test_timed_baseline_uses_separately_measured_reference_smoke_phases(lazy_fixture):
    measure, _, _ = lazy_fixture
    manifest, reference, candidate, _, _ = measure()
    for evidence in (reference, candidate):
        for index, probe in enumerate(evidence["results"][0]["smoke_observations"][0]):
            probe["result"] = {"status": "return", "value": index}
        evidence["results"][0]["result"] = {"status": "return", "value": 0}
    timed = {"results": [{"id": "iana", "result": {"status": "return", "value": 0}}],
             "smoke_evidence": reference}
    gate = project_checks._candidate_correctness_smoke_gate(candidate, timed, manifest)
    assert gate["passed"], gate
    del timed["smoke_evidence"]
    assert not project_checks._candidate_correctness_smoke_gate(candidate, timed, manifest)["passed"]


@pytest.mark.parametrize("shape", ["scenario", "projection"])
def test_observation_native_work_is_audited_but_not_charged_to_timed_calls(lazy_fixture, monkeypatch, shape):
    measure, state, _ = lazy_fixture
    module = sys.modules["cold_warm_fixture"]

    def observed(value):
        if state.native:
            math.ceil(1.5)
            state.counter += 1
        return value

    if shape == "scenario":
        monkeypatch.setattr(module, "observe", lambda result, _: observed(result))
    else:
        original = module.query
        class Value:
            @property
            def value(self):
                return observed(7)
        def query():
            original()
            return Value()
        monkeypatch.setattr(module, "query", query)
    manifest, reference, candidate, raw, path = measure(shape)
    assert [probe["native_timed_calls"]["delta"] for probe in raw["smoke_observations"]] == [1132, 4, 4]
    gate, counts, error = cumulative._observed_boundary(candidate, reference, manifest, ENTRIES, [], "math")
    assert error is None and gate["passed"], gate
    assert counts == {"iana": 4}
    path.write_text(json.dumps(project_checks._manifest_with_native_call_counts(manifest, counts)))
    state.initialized, state.counter = False, 0
    final = project_benchmark.run_manifest(path, mode="final", minimum_batch_seconds=.001)["results"][0]
    assert final["native_timed_calls"]["delta"] == final["native_timed_calls"]["expected"] == 36


def test_workload_collection_preserves_each_process_phase_receipts(lazy_fixture, tmp_path, monkeypatch):
    measure, _, _ = lazy_fixture
    manifest, _, _, raw, _ = measure()
    bundle = tmp_path / "runs/bundle"
    bundle.mkdir(parents=True)
    (bundle / "frozen-workloads.json").write_text(json.dumps(manifest))

    class FakeProfiler:
        def __init__(self, spec, extra_readable=()):
            self.scratch = tmp_path / "scratch"
            self.scratch.mkdir(exist_ok=True)
            self.timeout, self.output_chars = 1, 10000
            self.sandbox = SimpleNamespace(run=lambda *args, **kwargs:
                SimpleNamespace(returncode=0, timed_out=False, output=json.dumps({"results": [raw]})))
    monkeypatch.setattr(project_analysis, "ProjectProfiler", FakeProfiler)
    spec = SimpleNamespace(root=str(tmp_path), adapter={"extension_import_name": "demo._native"}, environment_lock={})
    result = project_analysis.execute_workloads(spec, manifest, "candidate", samples=2,
        package_root_override=tmp_path / "installed", timing_mode="smoke")
    row = result["results"][0]
    assert row["native_accounting_protocol"] == "cold-warm-v1"
    assert len(row["smoke_observations"]) == 2
    assert [[p["native_timed_calls"]["delta"] for p in process] for process in row["smoke_observations"]] == [
        [1131, 4, 4], [1131, 4, 4]]
    assert len(project_checks._smoke_phase_evidence(result)) == 3


@pytest.mark.parametrize("damage", ["reordered", "canonical", "protocol", "missing_result", "truncated"])
def test_incomplete_or_inconsistent_phase_receipts_are_rejected(lazy_fixture, damage):
    measure, _, _ = lazy_fixture
    _, _, candidate, _, _ = measure()
    row = copy.deepcopy(candidate["results"][0])
    if damage == "reordered":
        row["smoke_observations"][0].reverse()
    elif damage == "canonical":
        row["native_timed_calls"][0]["delta"] = 999
    elif damage == "protocol":
        del row["native_accounting_protocol"]
    elif damage == "missing_result":
        del row["smoke_observations"][0][1]["result"]
    else:
        row["smoke_observations"] = []
    with pytest.raises(ValueError, match="cold/warm|canonical|invalid warm"):
        project_checks._smoke_phase_evidence({"results": [row]})
