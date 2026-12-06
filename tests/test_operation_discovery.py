"""Measured operation tasks and bounded implementation experiments."""

import json
from pathlib import Path

import pytest

from harness.discovery import build_plan
from harness.experiment import (candidate_fingerprint, consider_extension, classify_termination,
                                measured_experiment_action, measurement_count,
                                reserve_measurement)
from harness.native_catalog import render_manifest, resolve_requests
from harness.operation_tasks import form_operation_tasks, operation_family
from harness.project_workloads import select_profiled_mix, workload_operation

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/parsimonious"


def _load(name):
    return json.loads((FIXTURES / name).read_text())


def test_measurement_reservation_is_idempotent_after_resume():
    state = {"search_measurements": []}
    assert reserve_measurement(state, "operation-a", "pair-1", "session-a")
    assert measurement_count(state) == 1

    resumed = json.loads(json.dumps(state))
    assert not reserve_measurement(resumed, "operation-a", "pair-1", "session-b")
    assert measurement_count(resumed) == 1
    assert resumed["search_measurements"] == [
        {"region_id": "operation-a", "key": "pair-1", "session": "session-b"}]

    assert reserve_measurement(resumed, "operation-a", "pair-2", "session-b")
    assert measurement_count(resumed) == 2
    assert measurement_count(resumed, "operation-a") == 2
    assert measurement_count(resumed, "operation-b") == 0


def test_saved_estimate_stop_is_not_a_measured_blocker():
    saved = _load("below-gate-estimate.json")
    assert saved["decision_state"] == "below-final-gate-estimate"
    assert saved["selection"]["total_achievable_relative_gain"] < 0.05
    assert classify_termination("accepted", {"status": "accepted"}) == "accepted"


def test_empty_actionable_handoff_is_a_controller_error():
    saved = _load("empty-actionable-handoff.json")
    assert saved["decision_state"] == "actionable"
    assert saved["search_rounds"] == []
    payload = {"blocker": {"code": "empty-actionable-queue"}, "state": "blocked"}
    assert classify_termination("blocked", payload) == "workload-or-evidence-blocker"


def test_constructor_only_mix_does_not_cover_processing():
    saved = _load("constructor-only-mix.json")
    families = {workload_operation(row) for row in saved["frozen_workloads"] if row.get("role") == "primary"}
    assert families == {"construction"}
    assert "processing" not in families


def test_observation_failure_stays_an_evidence_blocker():
    saved = _load("observation-failure.json")
    assert saved["blocker"]["code"] == "discovery-profile-failed"
    assert classify_termination("blocked", {"blocker": saved["blocker"]}) == "workload-or-evidence-blocker"


@pytest.mark.parametrize("terminal", ["cumulative_repair_limit", "cumulative_repair_stalled"])
@pytest.mark.parametrize("location", ["screen", "repair", "final"])
def test_measured_cumulative_stop_is_terminal_performance_failure(terminal, location):
    receipt = {"process_pairs": 3 if location != "final" else 405,
               "candidate_wheel_sha256": "reviewed-wheel"}
    payload = ({"performance": receipt} if location == "final" else
               {"diagnostic": {"stage": "performance",
                               "receipt" if location == "screen" else "performance": receipt}})
    assert classify_termination(terminal, payload) == "measured-performance-failure"


@pytest.mark.parametrize("terminal", ["cumulative_repair_limit", "cumulative_repair_stalled"])
@pytest.mark.parametrize("diagnostic", [None, {"stage": "review"}, {"stage": "correctness"},
    {"stage": "performance", "receipt": {}},
    {"stage": "performance", "receipt": {"process_pairs": 3}},
    {"stage": "performance", "receipt": {"process_pairs": True, "candidate_wheel_sha256": "wheel"}},
    {"stage": "performance", "receipt": {"process_pairs": 0, "candidate_wheel_sha256": "wheel"}},
    {"stage": "correctness", "receipt": {"process_pairs": 3, "candidate_wheel_sha256": "wheel"}}])
def test_unmeasured_cumulative_stop_is_implementation_failure(terminal, diagnostic):
    assert classify_termination(terminal, {"diagnostic": diagnostic}) == "implementation-failure"


def test_unclassified_and_cross_module_tasks_stay_advisory():
    members = [
        {"id": "left", "file": "pkg/a.py", "qualname": "scan", "line": 1, "shape": "unclassified",
         "workloads": [{"id": "w", "exclusive_seconds": 2.0}]},
        {"id": "right", "file": "pkg/b.py", "qualname": "Grammar", "line": 4, "shape": "unclassified",
         "workloads": [{"id": "w", "exclusive_seconds": 1.0}]},
    ]
    edges = [{"caller": "pkg/a.py::scan:1", "callee": "pkg/b.py::Grammar:4"}]
    tasks = form_operation_tasks(members=members, source_evidence={},
        member_samples={"left": {"w": 60}, "right": {"w": 30}},
        workload_stats={"w": {"total": 100, "wall": 1.0, "weight": 1.0,
                              "entry_roots": {"pkg/a.py::scan:1": 3}}},
        primary_ids=["w"], observed_edges=edges)
    assert len(tasks) == 1
    assert tasks[0]["member_ids"] == ["left", "right"]
    assert tasks[0]["initial_files"] == ["pkg/a.py", "pkg/b.py"]
    assert tasks[0]["advisory"] is True
    assert "unclassified" in tasks[0]["syntax_tags"]
    assert tasks[0]["entry_calls"] == 3
    assert tasks[0]["objective"].startswith("Investigate the measured processing operation")
    assert operation_family("Grammar") == "construction"
    assert operation_family("parse") == "processing"


def test_mix_requires_construction_and_processing(tmp_path):
    from types import SimpleNamespace
    from harness.project_workloads import _workload
    root = tmp_path / "reference"
    source = root / "demo" / "core.py"
    source.parent.mkdir(parents=True)
    source.write_text("def Grammar(text):\n    return text\ndef parse(text):\n    return text\n")
    spec = SimpleNamespace(root=str(tmp_path), reference="reference", package="demo", import_root=".",
                           adapter={"package": "demo", "modules": ["demo"]}, tests=[],
                           contract={"tests": {"roots": ["tests"], "files": [], "support_paths": []}})
    rows, evidence = [], []
    for name, seconds, case in (("Grammar", 3, "valid"), ("parse", 5, "valid"), ("parse", 4, "invalid")):
        row = _workload({"module": "demo", "function": name, "args": ["x"], "kwargs": {}},
                        "primary", len(rows) + 1, case)
        rows.append(row)
        evidence.append({"id": row["id"], "profile": {"hotspots": [
            {"path": "demo/core.py", "function": name, "line": 1 if name == "Grammar" else 3,
             "self_seconds": seconds}]}})
    selected, report = select_profiled_mix(
        {"schema_version": 1, "workloads": [rows[0]]},
        {"schema_version": 1, "workloads": rows}, {"results": evidence},
        suite_profile={"hotspots": []}, spec=spec, reference_root=root)
    families = {workload_operation(row) for row in selected["workloads"] if row["role"] == "primary"}
    assert {"construction", "processing"} <= families
    assert all(row["case"] != "invalid" for row in selected["workloads"] if row["role"] == "primary")
    assert report["function_reachability"] >= 0


def test_extension_needs_new_evidence_and_stops_at_the_cap():
    state = {"rounds": [], "experiment_allowance": {}, "crossing_extensions": {}, "allowance_marks": {}}
    operation = "pkg/a.py::scan::1"
    for index in range(4):
        state["rounds"].append({"region_id": operation, "outputs_equivalent": True,
                                 "native_calls_verified": True, "gain": False,
                                 "comparison": {"overall": {"speedup_ci95": [1.0, 1.01]}, "regressions": []}})
    assert consider_extension(state, operation) is None
    state["rounds"][-1]["comparison"]["overall"]["speedup_ci95"] = [1.02, 1.05]
    assert consider_extension(state, operation) == "supported-api-gain"
    assert state["experiment_allowance"][operation] == 6
    assert measured_experiment_action(
        {**state, "best_wheel_sha256": "abc"}, [], operation) == "review"
    failed = {"rounds": [
        {"region_id": operation, "mode": "search", "gain": False,
         "outputs_equivalent": False, "native_calls_verified": False}
        for _ in range(4)], "experiment_allowance": {}, "crossing_extensions": {},
        "allowance_marks": {}}
    assert measured_experiment_action(failed, [{"region_id": "next-operation"}], operation) == "continue"
    failed["search_measurements"] = [{"region_id": operation}] * 4
    assert measured_experiment_action(failed, [{"region_id": "next-operation"}], operation) == "next"
    exhausted = classify_termination("search_exhausted", {"stop_reason": "search_exhausted"})
    assert exhausted == "exhausted-exploration"


def test_catalog_grants_known_crates_and_records_misses(tmp_path):
    granted = resolve_requests(["regex", "unknown-crate"])
    assert granted["granted"][0]["name"] == "regex"
    assert granted["limitations"][0]["code"] == "catalog-miss"
    missing = resolve_requests(["memchr"], cache_root=tmp_path)
    assert missing["limitations"][0]["code"] == "cache-miss"
    (tmp_path / "memchr-2.7.4").mkdir()
    hit = resolve_requests(["memchr"], cache_root=tmp_path)
    assert hit["granted"][0]["version"] == "2.7.4"
    rendered = render_manifest("[dependencies]\npyo3 = \"=0.29.0\"\n", hit["granted"])
    assert 'memchr = "=2.7.4"' in rendered


def test_scope_path_rejects_escape_and_symlink(tmp_path):
    from harness.project_writer import validate_scope_path
    root = tmp_path / "task"
    (root / "candidate/pkg").mkdir(parents=True)
    (root / "candidate/pkg/mod.py").write_text("x = 1\n")
    assert validate_scope_path("candidate/pkg/mod.py", root).name == "mod.py"
    with pytest.raises(ValueError):
        validate_scope_path("../secret.py", root)
    with pytest.raises(ValueError):
        validate_scope_path("candidate/native/Cargo.toml", root)
    link = root / "candidate/pkg/link.py"
    link.symlink_to(root / "candidate/pkg/mod.py")
    with pytest.raises(ValueError):
        validate_scope_path("candidate/pkg/link.py", root)


def test_project_result_feed_uses_canonical_status():
    from harness.vm_feed import _subphase_line
    line = _subphase_line("project_result", {"status": "accepted", "operation": "parse",
                                              "termination_class": "accepted"})
    assert line == "subphase project_result status=accepted operation=parse termination=accepted"


def test_entry_root_normalization_sums_per_workload_counts(tmp_path):
    from types import SimpleNamespace
    root = tmp_path / "reference" / "src" / "pkg"
    root.mkdir(parents=True)
    (root / "mod.py").write_text(
        "class Parser:\n"
        "    def parse(self, text):\n"
        "        return text.strip()\n"
        "    def leaf(self, text):\n"
        "        return text\n")
    spec = SimpleNamespace(root=str(tmp_path), reference="reference", package="pkg", import_root="src",
                           adapter={"package": "pkg", "modules": ["pkg"]}, tests=[],
                           contract={"tests": {"roots": ["tests"], "files": [], "support_paths": []}})
    profile = {"opportunities": [
        {"id": "src/pkg/mod.py::Parser.parse::2", "file": "src/pkg/mod.py", "qualname": "Parser.parse",
         "function": "parse", "line": 2, "workloads": []},
        {"id": "src/pkg/mod.py::Parser.leaf::4", "file": "src/pkg/mod.py", "qualname": "Parser.leaf",
         "function": "leaf", "line": 4, "workloads": []},
    ]}
    evidence = {"complete": True, "fingerprint": "abc", "workloads": [
        {"id": "w1", "role": "primary", "weight": 1.0},
        {"id": "w2", "role": "primary", "weight": 1.0}], "results": [
        {"id": "w1", "role": "primary", "samples_ns": [1_000_000_000],
         "discovery_profile": {"complete": True, "py_spy": {"repetitions": [{
             "sample_count": 100, "python_function_samples": {
                 "src/pkg/mod.py::Parser.parse:2": 60, "src/pkg/mod.py::Parser.leaf:4": 40}}]},
          "entry_roots": {"pkg/mod.py::Parser.parse:3": 2, "pkg/mod.py::Parser.parse:2": 1,
                          "<frozen abc>::ABCMeta.__instancecheck__:117": 9},
          "edges": [{"caller": "pkg/mod.py::Parser.parse:2", "callee": "pkg/mod.py::Parser.leaf:4",
                     "calls": 4}]}},
        {"id": "w2", "role": "primary", "samples_ns": [1_000_000_000],
         "discovery_profile": {"complete": True, "py_spy": {"repetitions": [{
             "sample_count": 50, "python_function_samples": {"src/pkg/mod.py::Parser.parse:2": 50}}]},
          "entry_roots": {"pkg/mod.py::Parser.parse:2": 4, "pkg/missing.py::missing:1": 7},
          "edges": []}}]}
    plan = build_plan(spec, profile, evidence, calibration={"complete": True})
    assert plan["decision_state"] == "actionable"
    assert len(plan["tasks"]) == 1
    task = plan["tasks"][0]
    assert task["root_evidence"] == "observed-entry"
    assert task["entry_calls_by_workload"] == {"w1": 3, "w2": 4}
    assert task["entry_calls"] == 7
    assert task["scope"] == "operation"
    assert task["confidence"] == "incomplete-evidence"
    assert any(lead["member_id"].endswith("Parser.leaf::4") and lead["independent"] is False
               for lead in task["investigation_leads"])
    assert plan["sampling_attribution"]["entry_root_calls"] == 7
    assert plan["sampling_attribution"]["unresolved_entry_roots"] == [
        {"workload_id": "w2", "identity": "pkg/missing.py::missing:1", "calls": 7}]
    assert any("did not match pinned source" in item for item in plan["evidence_limitations"])
    assert plan["selection"]["overlap_policy"] == "nested-measurements-are-not-additive"
    assert "<frozen abc>" not in json.dumps(plan["sampling_attribution"]["unresolved_entry_roots"])


def test_missing_entry_evidence_is_inferred_not_observed():
    members = [
        {"id": "pkg/a.py::scan:1", "file": "pkg/a.py", "qualname": "scan", "line": 1},
        {"id": "pkg/a.py::render:4", "file": "pkg/a.py", "qualname": "render", "line": 4},
    ]
    tasks = form_operation_tasks(members=members, source_evidence={},
        member_samples={"pkg/a.py::scan:1": {"w": 40}, "pkg/a.py::render:4": {"w": 20}},
        workload_stats={"w": {"total": 100, "wall": 1.0, "weight": 1.0, "entry_roots": {},
                              "attribution": "py-spy-samples"}},
        primary_ids=["w"],
        observed_edges=[{"caller": "pkg/a.py::scan:1", "callee": "pkg/a.py::render:4"}])
    assert len(tasks) == 1
    assert tasks[0]["root_evidence"] == "inferred-entry"
    assert tasks[0]["entry_calls"] == 0
    assert tasks[0]["confidence"] == "inferred"
    assert any("no external-entry records" in item for item in tasks[0]["evidence_limitations"])
    assert tasks[0]["investigation_leads"][0]["member_id"] == "pkg/a.py::render:4"


def test_call_graph_never_moves_measured_time_across_workloads():
    members = [
        {"id": "parent", "file": "pkg/code.py", "qualname": "parent", "line": 1},
        {"id": "child", "file": "pkg/code.py", "qualname": "child", "line": 4},
    ]
    stats = {name: {"total": 100, "wall": 1.0, "entry_roots": {"parent": 2}}
             for name in ("connected", "unconnected")}
    tasks = form_operation_tasks(members=members, source_evidence={},
        member_samples={"child": {"connected": 20, "unconnected": 60}},
        workload_stats=stats, primary_ids=list(stats),
        observed_edges=[{"caller": "parent", "callee": "child", "workload_id": "connected"}])
    by_root = {task["entry_root"]: task for task in tasks}
    assert by_root["parent"]["measured_seconds"] == pytest.approx(0.2)
    assert by_root["parent"]["workload_ids"] == ["connected"]
    assert by_root["child"]["measured_seconds"] == pytest.approx(0.6)
    assert by_root["child"]["workload_ids"] == ["unconnected"]
    assert by_root["child"]["root_evidence"] == "unconnected-hot-region"


def test_cprofile_fallback_keeps_dependency_time_out_of_library_tasks(tmp_path):
    root = tmp_path / "reference"
    root.mkdir()
    (root / "demo.py").write_text("def parse(text):\n    return text.strip()\n")
    from types import SimpleNamespace
    spec = SimpleNamespace(root=str(tmp_path), reference="reference", adapter={})
    profile = {"opportunities": [{
        "file": "demo.py", "qualname": "parse", "line": 1,
        "workloads": [{"id": "w", "exclusive_seconds": 0.01}]}]}
    evidence = {"complete": True, "workloads": [{"id": "w", "role": "primary"}], "results": [{
        "id": "w", "samples_ns": [100_000_000], "profile": {"profile_total_seconds": 0.1},
        "discovery_profile": {"complete": True}}]}
    task, = build_plan(spec, profile, evidence)["tasks"]
    assert task["measurement_basis"] == {"w": "cprofile-share-fallback"}
    assert task["measured_seconds"] == pytest.approx(0.01)


def test_overlapping_caller_and_callee_are_not_independent_wins():
    members = [
        {"id": "caller", "file": "pkg/a.py", "qualname": "run", "line": 1},
        {"id": "callee", "file": "pkg/a.py", "qualname": "render", "line": 4},
    ]
    edges = [{"caller": "pkg/a.py::run:1", "callee": "pkg/a.py::render:4", "calls": 8}]
    stats = {"w": {"total": 100, "wall": 1.0, "weight": 1.0, "attribution": "py-spy-samples",
                   "entry_roots": {"pkg/a.py::run:1": 2, "pkg/a.py::render:4": 9}}}
    tasks = form_operation_tasks(members=members, source_evidence={},
        member_samples={"caller": {"w": 40}, "callee": {"w": 60}},
        workload_stats=stats, primary_ids=["w"], observed_edges=edges)
    by_root = {task["entry_root"]: task for task in tasks}
    assert set(by_root) == {"caller", "callee"}
    assert by_root["caller"]["scope"] == "operation"
    assert by_root["caller"]["measured_seconds"] == pytest.approx(1.0)
    assert by_root["callee"]["scope"] == "nested-lead"
    assert by_root["callee"]["measured_seconds"] == pytest.approx(0.6)
    assert by_root["callee"]["entry_calls"] == 9
    assert by_root["callee"]["independent"] is False
    assert by_root["callee"]["additive"] is False
    assert by_root["caller"]["entry_root"] in by_root["callee"]["enclosing_entry_roots"]
    assert by_root["caller"]["measured_seconds"] != by_root["callee"]["measured_seconds"]
    assert sum(task["measured_seconds"] for task in tasks) > 1.0
    assert any(lead["member_id"] == "callee" and lead["scope"] == "nested-lead"
               for lead in by_root["caller"]["investigation_leads"])


def _selection_spec(tmp_path):
    from types import SimpleNamespace
    root = tmp_path / "reference"
    source = root / "demo" / "core.py"
    source.parent.mkdir(parents=True)
    source.write_text("def parse(text):\n    return text\ndef format_text(text):\n    return text\n")
    spec = SimpleNamespace(root=str(tmp_path), reference="reference", package="demo", import_root=".",
                           adapter={"package": "demo", "modules": ["demo"]}, tests=[],
                           contract={"tests": {"roots": ["tests"], "files": [], "support_paths": []}})
    return spec, root


def test_timed_candidates_remain_regressions_when_profiles_are_empty(tmp_path):
    from harness.project_workloads import _workload
    spec, root = _selection_spec(tmp_path)
    primary = _workload({"module": "demo", "function": "parse", "args": ["hot"], "kwargs": {}},
                        "primary", 1, "valid")
    quiet = _workload({"module": "demo", "function": "format_text", "args": ["boundary"], "kwargs": {}},
                      "primary", 1, "valid")
    other = _workload({"module": "demo", "function": "parse", "args": ["other-boundary"], "kwargs": {}},
                      "primary", 2, "valid")
    evidence = {"results": [
        {"id": primary["id"], "samples_ns": [1_000_000], "profile": {"hotspots": [
            {"path": "demo/core.py", "function": "parse", "line": 1, "self_seconds": 5}]}},
        {"id": quiet["id"], "samples_ns": [2_000_000], "profile": {"hotspots": []}},
        {"id": other["id"], "samples_ns": [3_000_000], "profile": {"hotspots": []}},
    ]}
    suite = [{"path": "demo/core.py", "function": "parse", "line": 1, "self_seconds": 5}]
    selected, report = select_profiled_mix(
        {"schema_version": 1, "workloads": [primary]},
        {"schema_version": 1, "workloads": [primary, quiet, other]}, evidence,
        suite_profile={"hotspots": suite}, spec=spec, reference_root=root,
        screening={"rejection_summary": {"infrastructure": 1}})
    roles = {row["id"]: row["role"] for row in selected["workloads"]}
    assert roles[primary["id"]] == "primary"
    assert roles[quiet["id"]] == "regression"
    assert roles[other["id"]] == "regression"
    assert report["selected_regression_count"] == 2
    assert report["regression_diagnostic"] is None
    assert report["automatic_mix_complete"] is True
    assert report["blocker_code"] is None
    assert report["observation_failures"] == {"infrastructure": 1}


def test_failed_observation_reports_why_no_regression_was_frozen(tmp_path):
    from harness.project_workloads import _workload
    spec, root = _selection_spec(tmp_path)
    primary = _workload({"module": "demo", "function": "parse", "args": ["hot"], "kwargs": {}},
                        "primary", 1, "valid")
    evidence = {"results": [{"id": primary["id"], "samples_ns": [1_000_000], "profile": {"hotspots": [
        {"path": "demo/core.py", "function": "parse", "line": 1, "self_seconds": 5}]}}]}
    suite = [{"path": "demo/core.py", "function": "parse", "line": 1, "self_seconds": 5}]
    selected, report = select_profiled_mix(
        {"schema_version": 1, "workloads": [primary]},
        {"schema_version": 1, "workloads": [primary]}, evidence,
        suite_profile={"hotspots": suite}, spec=spec, reference_root=root,
        screening={"rejection_summary": {"infrastructure": 1}})
    assert [row["role"] for row in selected["workloads"]] == ["primary"]
    assert report["selected_regression_count"] == 0
    assert "infrastructure=1" in report["regression_diagnostic"]
    assert report["regression_continuation"] == "diagnostic-only"
    assert report["automatic_mix_complete"] is True
    assert report["blocker_code"] is None


def test_teardown_after_pickup_is_completion():
    from harness.cloud import _teardown_disconnect
    record = {"collection_status": "collected", "artifact_manifest": {"sha256": "abc"}}
    assert _teardown_disconnect(record, RuntimeError("Connection closed by remote host"))
    assert not _teardown_disconnect(record, RuntimeError("permission denied"))
    assert not _teardown_disconnect({"collection_status": "pending"}, RuntimeError("Connection closed"))
