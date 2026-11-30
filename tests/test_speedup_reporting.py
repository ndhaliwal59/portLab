import copy

import pytest

from harness.project_analysis import paired_compare, summarize_performance
from harness.project_run_state import _run_result
from harness.report import project_speedup_summary, report
from harness.store import Store


def measurements(values, roles=None):
    roles = roles or {}
    return {"workload_hash": "frozen", "workloads": {"workloads": [
        {"id": key, "role": roles.get(key, "primary")} for key in values]},
        "results": [{"id": key, "samples_ns": [value] * 9, "peak_rss_bytes": 1000}
                    for key, value in values.items()]}


def performance():
    before = measurements({"hot": 100, "fallback": 900}, {"fallback": "regression"})
    after = measurements({"hot": 10, "fallback": 900}, {"fallback": "regression"})
    return {"comparison": paired_compare(before, after), "workload_hash": "frozen",
            "candidate_wheel_sha256": "candidate"}


def test_overall_uses_total_runtime_of_primary_mix_only():
    comparison = performance()["comparison"]
    overall = comparison["overall"]
    assert overall["speedup"] == pytest.approx(10)
    assert overall["speedup_ci95"] == pytest.approx([10] * 2)
    assert overall["runtime_improvement"] == pytest.approx(.9)
    assert overall["reference_total_ns"] == 100
    assert overall["candidate_total_ns"] == 10
    assert overall["workload_ids"] == ["hot"]
    assert overall["workload_count"] == 1
    assert overall["invocations_per_workload"] == 1
    assert overall["method"] == "ratio_of_summed_median_runtimes"
    # Correctness witnesses stay in the comparison, but cannot distort the
    # declared primary performance mix.
    assert next(c for c in comparison["cases"] if c["id"] == "hot")["speedup"] == 10


def test_overall_reports_slowdown_despite_large_targeted_gain():
    before = measurements({"hot": 100, "bulk": 1000})
    after = measurements({"hot": 1, "bulk": 2000})
    comparison = paired_compare(before, after)
    assert comparison["overall"]["speedup"] == pytest.approx(1100 / 2001)
    assert comparison["overall"]["runtime_improvement"] < 0
    summary = summarize_performance({"comparison": comparison})
    assert [r["id"] for r in summary["targeted_workloads"]] == ["bulk", "hot"]
    assert summary["targeted_workloads"][1]["speedup"] == 100
    assert not comparison["passed"]


def test_overall_bootstrap_is_deterministic_and_order_independent():
    before = measurements({"hot": 100, "bulk": 500})
    after = measurements({"hot": 20, "bulk": 450})
    before["results"][0]["samples_ns"] = [80, 90, 95, 100, 101, 110, 115, 120, 125]
    expected = paired_compare(before, after)["overall"]
    assert expected["speedup_ci95"][0] < expected["speedup"] < expected["speedup_ci95"][1]
    before["results"].reverse()
    after["results"].reverse()
    assert paired_compare(before, after)["overall"] == expected


@pytest.mark.parametrize("change", ["duplicate", "missing", "extra"])
def test_overall_cannot_label_partial_or_duplicate_evidence_as_whole_suite(change):
    before = measurements({"hot": 100, "fallback": 900})
    after = copy.deepcopy(before)
    if change == "duplicate":
        before["results"].append(copy.deepcopy(before["results"][0]))
    elif change == "missing":
        before["results"].pop()
        after["results"].pop()
    else:
        for side in (before, after):
            side["results"].append({"id": "extra", "samples_ns": [1] * 9, "peak_rss_bytes": 1000})
    with pytest.raises(ValueError, match="every frozen workload"):
        paired_compare(before, after)


def test_historical_ratios_never_invent_an_overall_number():
    legacy = {"comparison": {"cases": [
        {"id": "hot", "role": "primary", "speedup": 10, "speedup_ci95": [9, 11]},
        {"id": "fallback", "role": "regression", "speedup": 1}]}}
    summary = summarize_performance(legacy)
    assert summary["overall"]["available"] is False
    assert "speedup" not in summary["overall"]
    assert summary["targeted_workloads"][0]["speedup"] == 10


def test_result_store_report_and_collection_share_summary_without_changing_evidence(tmp_path):
    measured = performance()
    payload = {"accepted_commit": "accepted", "performance": measured}
    original = copy.deepcopy(payload)
    store = Store(tmp_path)
    try:
        store.create("run", {"project_id": "unrelated-library", "project": {"name": "demo"}})
        result = _run_result(store, "run", "accepted", payload)
        expected = summarize_performance(measured)
        assert result["speedup_summary"] == expected
        assert payload == original
        assert project_speedup_summary(store.events("run", "project_result")) == expected
        # A later benchmark must not replace the measurements of the wheel
        # actually accepted by this run.
        store.event("run", "project_benchmark", {**measured, "candidate_wheel_sha256": "later"})
        assert report(store)["runs"][0]["speedup_summary"] == expected
        assert expected["candidate_wheel_sha256"] == "candidate"
    finally:
        store.close()


def test_standalone_benchmark_is_reported_when_no_acceptance_exists():
    measured = performance()
    assert project_speedup_summary([{"kind": "project_benchmark", "payload": measured}]) == summarize_performance(measured)
    assert project_speedup_summary([]) is None


def test_search_round_measurement_is_reported_as_unaccepted_evidence():
    measured = {**performance(), "measurement_mode": "search"}
    events = [{"kind": "optimizer_search_round", "payload": {
        "region_id": "sqlparse/lexer.py::Lexer.add_keywords::88",
        "measurement": measured}}]
    evidence = __import__("harness.report", fromlist=["project_performance_evidence"])
    row = evidence.project_performance_evidence(events)[0]
    assert row["stage"] == "search"
    assert row["accepted"] is False
    assert row["overall"]["speedup"] == pytest.approx(10)
    assert row["regressions"] == []


def test_report_handles_string_project_metadata_from_project_runs(tmp_path):
    store = Store(tmp_path)
    try:
        store.create("project-run", {"project_id": "inflection-ebddf134c4", "project": "inflection"})
        row = report(store)["runs"][0]
        assert row["library"] == "inflection"
        assert row["source_hash"] is None
    finally:
        store.close()


def test_report_summarizes_request_and_tool_time_without_merging_categories(tmp_path):
    store = Store(tmp_path)
    try:
        store.create("timed-run", {"project_id": "demo"})
        store.event("timed-run", "api_timing", {"session": "writer", "elapsed_seconds": 2.5,
                                                  "request_bytes": 1200})
        store.event("timed-run", "api_timing", {"session": "writer", "elapsed_seconds": 1.5,
                                                  "request_bytes": 800})
        store.event("timed-run", "tool_timing", {"session": "writer", "name": "mapped_tests",
                                                   "elapsed_seconds": 9.0})

        timing = report(store)["runs"][0]["timing"]

        assert timing == {"model_requests": 2, "api_seconds": 4.0,
            "request_bytes": 2000, "average_request_bytes": 1000,
            "tool_seconds": {"mapped_tests": 9.0}}
    finally:
        store.close()
