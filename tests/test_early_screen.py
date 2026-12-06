from copy import deepcopy
from dataclasses import dataclass

import pytest

from harness import cumulative


@dataclass
class Spec:
    root: str


def evidence(manifest, values, *, changed_output=False):
    return {"workloads": manifest, "results": [
        {"id": key, "role": "primary", "result": {"value": key if not changed_output else "different"},
         "samples_ns": samples, "peak_rss_bytes": 1000,
         "peak_rss_samples": [1000] * len(samples), "timing_target_met": True}
        for key, samples in values.items()]}


def screen(tmp_path, monkeypatch, *, control_after, hot_after=None, changed_output=False):
    manifest = {"schema_version": 1, "workloads": [
        {"id": key, "role": "primary", "module": "demo", "function": "run", "args": []}
        for key in ("hot", "control")]}
    calls = []

    def paired(_spec, primary, _site, **options):
        index = len(calls)
        calls.append(options)
        a = evidence(primary, {"hot": [1000] * 3, "control": [100] * 3})
        b = evidence(primary, {"hot": (hot_after or [[400] * 3] * 3)[index],
                               "control": control_after[index]}, changed_output=changed_output)
        return a, b

    monkeypatch.setattr(cumulative.project_analysis, "execute_paired_workloads", paired)
    monkeypatch.setattr(cumulative.project_package, "installed_site_hash", lambda _site: "site-hash")
    monkeypatch.setattr(cumulative.project_profiling, "_discovery_measurement_host", lambda: "host")
    result = cumulative._broad_mix_screen(Spec(str(tmp_path)), tmp_path, manifest,
        tmp_path / "candidate", tmp_path / "reference", "wheel", "frozen", tmp_path / "pairs", checkpoint="head")
    return result, calls


def test_archived_three_pair_screen_policy(tmp_path, monkeypatch):
    result, calls = screen(tmp_path, monkeypatch, control_after=[[100] * 3] * 3)
    assert result["passed"] and result["process_pairs"] == 3
    assert len(calls) == 1 and calls[0]["minimum_batch_seconds"] == .015
    assert "never acceptance" in result["measurement_role"]


def test_archived_screen_rejects_repeated_regression_and_low_gain(tmp_path, monkeypatch):
    result, calls = screen(tmp_path, monkeypatch, control_after=[[130] * 3] * 3)
    assert not result["passed"] and len(calls) == 1
    assert result["comparison"]["regressions"] == ["control"]
    result, _ = screen(tmp_path, monkeypatch, control_after=[[100] * 3] * 3,
                       hot_after=[[1000] * 3] * 3)
    assert not result["passed"]


def test_outputs_are_checked_separately_from_screen_timing(tmp_path, monkeypatch):
    result, calls = screen(tmp_path, monkeypatch, control_after=[[100] * 3] * 3, changed_output=True)
    assert not result["passed"] and len(calls) == 1
    assert cumulative._screen_repair_diagnostic(result)["stage"] == "correctness"


def test_pool_rejects_workload_or_output_changes():
    manifest = {"schema_version": 1, "workloads": [{"id": "control", "role": "primary"}]}
    a = evidence(manifest, {"control": [100] * 3})
    changed = deepcopy(a)
    changed["results"][0]["result"] = {"value": "different"}
    with pytest.raises(ValueError, match="output changed"):
        cumulative._pool_screen_rounds([a, changed])
    changed = deepcopy(a)
    changed["workloads"]["workloads"][0]["id"] = "other"
    with pytest.raises(ValueError, match="workload set"):
        cumulative._pool_screen_rounds([a, changed])


def test_screen_feedback_distinguishes_aggregate_gain_from_case_regressions(tmp_path, monkeypatch):
    result, _ = screen(tmp_path, monkeypatch, control_after=[[130] * 3] * 3)
    feedback = cumulative._screen_repair_diagnostic(result)
    assert not result['passed']
    assert all(value > 0 for value in feedback['performance']['pair_runtime_improvement_percent'])
    assert 'not a slowdown' in feedback['performance']['interpretation']
    regressed = feedback['performance']['regressed_case_timings']
    assert regressed[0]['id'] == 'control'
    assert regressed[0]['candidate_median_ns'] > regressed[0]['reference_median_ns']
