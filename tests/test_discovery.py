"""Deterministic CPU hotspot discovery."""

from pathlib import Path
from types import SimpleNamespace
import ast
import hashlib
import json
import math

import pytest

from harness.discovery import SCHEMA as DISCOVERY_SCHEMA, add_sampled_inventory
from harness.project_analysis import discover_candidates
from harness.project_writer import (
    _eligibility_inconsistency,
    _ranked_writer_regions,
    _stable_region_id,
)
from harness.project_profiling import _ensure_discovery_plan, _terminal_no_worthwhile_payload
from harness.project_checks import _validate_writer_native_boundary
from harness.source_identity import (
    collect_profile_rows, index_tree, is_harness_frame, is_library_source, match_frame,
    parse_source, pinned_source_file, python_identity, source_classification,
)


def _spec(root):
    return SimpleNamespace(package="demo", import_root=".", adapter={"package": "demo", "modules": ["demo"]},
                           tests=["tests/test_demo.py"])


def _manifest(extra=None):
    workloads = [
        {"id": "primary", "role": "primary", "case": "valid", "native_required": True},
        {"id": "fallback", "role": "regression", "case": "fallback", "native_required": False}]
    if extra:
        workloads.extend(extra)
    return {"schema_version": 1, "workloads": workloads}


def _hotspot(path, function, line, seconds, calls=100, cumulative=None, **fields):
    row = {"path": path, "source_path": path, "line": line, "function": function,
           "calls": calls, "self_seconds": seconds,
           "cumulative_seconds": cumulative if cumulative is not None else seconds}
    row.update(fields)
    return row


def _profile(suite_seconds, workload_seconds, *, function="parse", line=1, calls=100,
             wall_ns=100_000_000, profile_total=None, extra_hotspots=None, extra_workload=None):
    hotspot = _hotspot("demo/parse.py", function, line, suite_seconds, calls=calls)
    workload = _hotspot("demo/parse.py", function, line, workload_seconds, calls=calls)
    suite_rows = [hotspot, *(extra_hotspots or [])]
    workload_rows = [workload, *(extra_workload or [])]
    total = profile_total
    if total is None:
        total = max(1.0, sum(row["self_seconds"] for row in suite_rows) + 1e-9)
    return {
        "hotspots": suite_rows,
        "profile_total_seconds": total,
        "python": python_identity(),
        "workload_attribution": {"results": [
            {"id": "primary", "role": "primary", "samples_ns": [wall_ns] * 9,
             "profile": {"hotspots": workload_rows, "profile_total_seconds": total}},
            {"id": "fallback", "role": "regression", "samples_ns": [10_000_000] * 9,
             "profile": {"hotspots": [], "profile_total_seconds": 1.0}}]}}


def _write_source(root, source):
    path = root / "demo/parse.py"
    path.parent.mkdir(parents=True)
    path.write_text(source)
    test = root / "tests/test_demo.py"
    test.parent.mkdir()
    test.write_text("from demo.parse import parse\n\ndef test_parse():\n    parse('a')\n")
    return path


def test_ranking_keeps_sub_one_percent_and_regression_only_rows(tmp_path):
    _write_source(tmp_path, "def parse(text):\n    total = 0\n    for item in text:\n        total += ord(item)\n    return total\n\n"
                   "def idle(value):\n    return value\n")
    profile = _profile(0.2, 0.3, calls=1000)
    profile["hotspots"].append(_hotspot("demo/parse.py", "idle", 7, 0.001, calls=10))
    profile["workload_attribution"]["results"][0]["profile"]["hotspots"].append(
        _hotspot("demo/parse.py", "idle", 7, 0.001, calls=10))
    reversed_profile = json.loads(json.dumps(profile))
    reversed_profile["hotspots"] = list(reversed(reversed_profile["hotspots"]))
    reversed_profile["workload_attribution"]["results"][0]["profile"]["hotspots"] = list(
        reversed(reversed_profile["workload_attribution"]["results"][0]["profile"]["hotspots"]))

    plan = discover_candidates(_spec(tmp_path), profile, _manifest(), tmp_path)
    reversed_plan = discover_candidates(_spec(tmp_path), reversed_profile, _manifest(), tmp_path)

    assert plan["schema"] == "discovery-inventory-v1"
    assert [row["function"] for row in plan["opportunities"]] == ["parse", "idle"]
    assert all("writer_selected" not in row for row in plan["opportunities"])
    assert {row["function"] for row in plan["omitted"]} == set()
    assert [row["id"] for row in plan["opportunities"]] == [row["id"] for row in reversed_plan["opportunities"]]
    zero = _profile(0.0, 0.0, calls=0)
    zero["hotspots"][0]["self_seconds"] = 0.0
    zero["workload_attribution"]["results"][0]["profile"]["hotspots"][0]["self_seconds"] = 0.0
    empty = discover_candidates(_spec(tmp_path), zero, _manifest(), tmp_path)
    assert empty["omitted"][0]["reason"] == "zero_exclusive_time"


def test_inventory_has_no_writer_gate_or_selection(tmp_path):
    _write_source(tmp_path, "def parse(text):\n    return text.strip()\n")
    profile = _profile(0.2, 0.003, wall_ns=10_000_000_000)

    inventory = discover_candidates(_spec(tmp_path), profile, _manifest(), tmp_path)

    assert inventory["schema"] == "discovery-inventory-v1"
    assert inventory["decision_state"] == "inventory-ready"
    assert [row["function"] for row in inventory["opportunities"]] == ["parse"]
    assert "writer_coverage" not in inventory
    assert "tasks" not in inventory
    assert "writer_selected" not in inventory["opportunities"][0]


def test_missing_primary_profile_blocks_discovery(tmp_path):
    _write_source(tmp_path, "def parse(text):\n    return text\n")
    profile = _profile(0.2, 0.2)
    profile["workload_attribution"]["results"][0]["profile"] = None
    plan = discover_candidates(_spec(tmp_path), profile, _manifest(), tmp_path)
    assert plan["decision_state"] == "blocked"
    assert plan["blocker"]["code"] == "workload-profile-missing"


def test_unmatched_tests_fall_back_to_the_suite(tmp_path):
    _write_source(tmp_path, "def parse(text):\n    return text\n")
    (tmp_path / "tests/test_demo.py").write_text("def test_other():\n    assert True\n")
    plan = discover_candidates(_spec(tmp_path), _profile(1.0, 1.0, calls=1), _manifest(), tmp_path)
    assert plan["opportunities"][0]["tests_unspecific"] is True
    assert plan["opportunities"][0]["tests"] == ["tests/test_demo.py"]


def test_writer_boundary_is_checked_after_implementation():
    manifest = {"workloads": [
        {"id": "primary", "role": "primary", "case": "valid", "native_required": True},
        {"id": "fallback", "role": "regression", "case": "fallback", "native_required": False}]}
    assert _validate_writer_native_boundary(manifest, {"primary": 2, "fallback": 0}) == {
        "primary": 2, "fallback": 0}
    with pytest.raises(ValueError, match="Python path"):
        _validate_writer_native_boundary(manifest, {"primary": 1, "fallback": 1})
    with pytest.raises(ValueError, match="at least one primary"):
        _validate_writer_native_boundary(manifest, {"primary": 0, "fallback": 0})


def test_long_suite_profile_does_not_outrank_primary_share(tmp_path):
    (tmp_path / "demo").mkdir()
    (tmp_path / "demo/hot.py").write_text("def hot(value):\n    return value\n")
    (tmp_path / "demo/cold.py").write_text("def cold(value):\n    return value\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_demo.py").write_text("from demo.hot import hot\n")
    profile = {
        "hotspots": [_hotspot("demo/cold.py", "cold", 1, 9.0),
                     _hotspot("demo/hot.py", "hot", 1, 0.1)],
        "profile_total_seconds": 10.0,
        "workload_attribution": {"results": [
            {"id": "primary", "role": "primary", "samples_ns": [100_000_000] * 9,
             "profile": {"hotspots": [_hotspot("demo/hot.py", "hot", 1, 0.4)],
                         "profile_total_seconds": 1.0}},
            {"id": "fallback", "role": "regression", "samples_ns": [10_000_000] * 9,
             "profile": {"hotspots": [_hotspot("demo/cold.py", "cold", 1, 0.5)],
                         "profile_total_seconds": 1.0}}]}}
    plan = discover_candidates(_spec(tmp_path), profile, _manifest(), tmp_path)
    assert [row["function"] for row in plan["opportunities"]] == ["hot", "cold"]
    assert all("writer_selected" not in row for row in plan["opportunities"])


def test_file_of_small_primary_functions_precedes_suite_heavy_file(tmp_path):
    (tmp_path / "demo").mkdir()
    (tmp_path / "demo/many.py").write_text("def a(v):\n    return v\ndef b(v):\n    return v\n")
    (tmp_path / "demo/suite.py").write_text("def heavy(v):\n    return v\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_demo.py").write_text("from demo.many import a\n")
    profile = {
        "hotspots": [_hotspot("demo/suite.py", "heavy", 1, 8.0),
                     _hotspot("demo/many.py", "a", 1, 0.1),
                     _hotspot("demo/many.py", "b", 3, 0.1)],
        "profile_total_seconds": 10.0,
        "workload_attribution": {"results": [
            {"id": "primary", "role": "primary", "samples_ns": [100_000_000] * 9,
             "profile": {"hotspots": [_hotspot("demo/many.py", "a", 1, 0.4),
                                      _hotspot("demo/many.py", "b", 3, 0.4)],
                         "profile_total_seconds": 1.0}},
            {"id": "fallback", "role": "regression", "samples_ns": [10_000_000] * 9,
             "profile": {"hotspots": [], "profile_total_seconds": 1.0}}]}}
    plan = discover_candidates(_spec(tmp_path), profile, _manifest(), tmp_path)
    assert {row["file"] for row in plan["opportunities"]} == {"demo/many.py", "demo/suite.py"}


def test_wall_weighted_primary_share_lets_a_long_workload_dominate(tmp_path):
    _write_source(tmp_path, "def parse(text):\n    return text\ndef other(text):\n    return text\n")
    profile = _profile(0.1, 0.1)
    profile["workload_attribution"]["results"] = [
        {"id": "short", "role": "primary", "samples_ns": [10_000_000] * 9,
         "profile": {"hotspots": [_hotspot("demo/parse.py", "other", 2, 0.9)],
                     "profile_total_seconds": 1.0}},
        {"id": "long", "role": "primary", "samples_ns": [1_000_000_000] * 9,
         "profile": {"hotspots": [_hotspot("demo/parse.py", "parse", 1, 0.9)],
                     "profile_total_seconds": 1.0}},
        {"id": "fallback", "role": "regression", "samples_ns": [10_000_000] * 9,
         "profile": {"hotspots": [], "profile_total_seconds": 1.0}}]
    profile["hotspots"] = [_hotspot("demo/parse.py", "parse", 1, 0.1),
                           _hotspot("demo/parse.py", "other", 2, 0.1)]
    manifest = _manifest([{"id": "short", "role": "primary", "case": "valid", "native_required": True}])
    manifest["workloads"][0]["id"] = "long"
    plan = discover_candidates(_spec(tmp_path), profile, manifest, tmp_path)
    assert plan["opportunities"][0]["function"] == "parse"


def test_inventory_includes_all_files_without_a_file_cap(tmp_path):
    (tmp_path / "demo").mkdir()
    files = []
    hotspots = []
    workload_rows = []
    for index in range(10):
        name = f"mod{index}"
        (tmp_path / f"demo/{name}.py").write_text(f"def work(value):\n    return value\n")
        files.append(f"demo/{name}.py")
        hotspots.append(_hotspot(f"demo/{name}.py", "work", 1, 0.05))
        workload_rows.append(_hotspot(f"demo/{name}.py", "work", 1, 0.1))
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_demo.py").write_text("from demo.mod0 import work\n")
    profile = {"hotspots": hotspots, "profile_total_seconds": 2.0,
               "workload_attribution": {"results": [
                   {"id": "primary", "role": "primary", "samples_ns": [100_000_000] * 9,
                    "profile": {"hotspots": workload_rows, "profile_total_seconds": 1.0}},
                   {"id": "fallback", "role": "regression", "samples_ns": [10_000_000] * 9,
                    "profile": {"hotspots": [], "profile_total_seconds": 1.0}}]}}
    plan = discover_candidates(_spec(tmp_path), profile, _manifest(), tmp_path)
    assert len(plan["opportunities"]) == 10
    assert len({row["file"] for row in plan["opportunities"]}) == 10
    assert all("writer_selected" not in row for row in plan["opportunities"])


def test_terminal_states(tmp_path):
    _write_source(tmp_path, "def parse(text):\n    return text\n")
    missing = _profile(0.2, 0.2)
    missing["workload_attribution"]["results"][0]["profile"] = None
    assert discover_candidates(_spec(tmp_path), missing, _manifest(), tmp_path)["blocker"]["code"] == (
        "workload-profile-missing")

    unresolved = _profile(0.2, 0.2)
    unresolved["hotspots"][0]["function"] = "missing"
    unresolved["workload_attribution"]["results"][0]["profile"]["hotspots"][0]["function"] = "missing"
    blocked = discover_candidates(_spec(tmp_path), unresolved, _manifest(), tmp_path)
    assert blocked["decision_state"] == "blocked"
    assert blocked["blocker"]["code"] == "unresolved-source-attribution"

    empty = _profile(0.0, 0.0)
    empty["hotspots"] = []
    empty["workload_attribution"]["results"][0]["profile"]["hotspots"] = []
    assert discover_candidates(_spec(tmp_path), empty, _manifest(), tmp_path)["decision_state"] == (
        "inventory-ready")

    suite_only = _profile(0.4, 0.0)
    suite_only["workload_attribution"]["results"][0]["profile"]["hotspots"] = []
    assert discover_candidates(_spec(tmp_path), suite_only, _manifest(), tmp_path)["decision_state"] == (
        "inventory-ready")

    tiny = _profile(0.001, 0.001, profile_total=10.0)
    tiny["workload_attribution"]["results"][0]["profile"]["profile_total_seconds"] = 10.0
    tiny["hotspots"].append(_hotspot("demo/parse.py", "missing", 99, 0.2))
    tiny["workload_attribution"]["results"][0]["profile"]["hotspots"].append(
        _hotspot("demo/parse.py", "missing", 99, 0.2))
    stop = discover_candidates(_spec(tmp_path), tiny, _manifest(), tmp_path)
    assert stop["decision_state"] == "inventory-ready"
    tiny["hotspots"].pop()
    tiny["workload_attribution"]["results"][0]["profile"]["hotspots"].pop()
    below = discover_candidates(_spec(tmp_path), tiny, _manifest(), tmp_path)
    assert below["decision_state"] == "inventory-ready"
    assert below["opportunities"]


def test_identity_cases(tmp_path):
    source = '''
class Owner:
    def work(self):
        return 1
class Other:
    def work(self):
        return 2
def outer():
    def inner():
        return 3
    return inner
@property
def decorated(self):
    return 4
def __getitem__(self, key):
    yield key
async def fetch():
    return 5
value = lambda x: x
region = lambda a: a; other = lambda b: b
'''
    path = tmp_path / "demo/parse.py"
    path.parent.mkdir()
    path.write_text(source)
    tree = ast.parse(source)
    index = index_tree(tree, "demo/parse.py")
    owner = match_frame(index, "work", 3, path="demo/parse.py")
    other = match_frame(index, "work", 6, path="demo/parse.py")
    assert owner.identity.qualname == "Owner.work"
    assert other.identity.qualname == "Other.work"
    inner = match_frame(index, "inner", 9, path="demo/parse.py")
    assert inner.identity.qualname == "outer.<locals>.inner"
    decorated = match_frame(index, "decorated", 12, path="demo/parse.py")
    assert decorated.identity is not None
    assert match_frame(index, "Owner", 2, path="demo/parse.py").diagnostic["code"] == "class_body"
    same_line = match_frame(index, "<lambda>", 20, path="demo/parse.py")
    assert same_line.diagnostic["code"] == "ambiguous_anonymous_region"
    module_lambda = match_frame(index, "<lambda>", 19, path="demo/parse.py")
    assert module_lambda.identity.kind == "<lambda>"
    assert match_frame(index, "<module>", 1, path="demo/parse.py").diagnostic["code"] == "module_init"


def test_lambda_fold_credits_owner_and_omits_anonymous_calls(tmp_path):
    _write_source(tmp_path, "def parse(text):\n    return (lambda item: item)(text)\n")
    profile = _profile(0.1, 0.1)
    profile["hotspots"].append(_hotspot("demo/parse.py", "<lambda>", 2, 0.3, calls=50, cumulative=0.4))
    profile["workload_attribution"]["results"][0]["profile"]["hotspots"].append(
        _hotspot("demo/parse.py", "<lambda>", 2, 0.3, calls=50, cumulative=0.4))
    plan = discover_candidates(_spec(tmp_path), profile, _manifest(), tmp_path)
    parse = plan["opportunities"][0]
    assert parse["function"] == "parse"
    assert parse["suite"]["calls"] == 100
    assert parse["suite"]["exclusive_seconds"] == pytest.approx(0.4)
    assert parse["contributors"][0]["kind"] == "<lambda>"
    assert parse["contributors"][0]["suite"]["calls"] == 50


def test_missing_listcomp_frame_is_not_invented(tmp_path):
    _write_source(tmp_path, "def parse(text):\n    return [item for item in text]\n")
    plan = discover_candidates(_spec(tmp_path), _profile(0.4, 0.4), _manifest(), tmp_path)
    assert plan["opportunities"][0]["contributors"] == []
    assert plan["python"] == python_identity()


def test_paths_reject_symlink_escape(tmp_path):
    _write_source(tmp_path, "def parse(text):\n    return text\n")
    outside = tmp_path / "outside.py"
    outside.write_text("def parse(text):\n    return text\n")
    link = tmp_path / "demo/escaped.py"
    link.symlink_to(outside)
    assert pinned_source_file(_spec(tmp_path), tmp_path, "demo/escaped.py") is None


def test_coding_cookie_indexes_non_utf8(tmp_path):
    path = tmp_path / "demo/parse.py"
    path.parent.mkdir()
    path.write_bytes(b"# coding: latin-1\ndef parse(text):\n    return 'caf\xe9'\n")
    tree = parse_source(path)
    assert any(isinstance(node, ast.FunctionDef) and node.name == "parse" for node in ast.walk(tree))


def test_dynamic_attribution_and_breadth(tmp_path):
    _write_source(tmp_path, "class Parser:\n    def parse(self, text):\n        return text\n")
    (tmp_path / "tests/test_other.py").write_text("from demo.parse import Parser\n")
    spec = _spec(tmp_path)
    spec.tests = ["tests/test_demo.py", "tests/test_other.py"]
    profile = _profile(0.4, 0.4, function="parse", line=2)
    profile["test_profiles"] = [
        {"node_id": "tests/test_demo.py::test_parse", "phase": "call", "file": "tests/test_demo.py",
         "hotspots": [_hotspot("demo/parse.py", "parse", 2, 0.2)]},
        {"node_id": "tests/test_other.py::test_setup", "phase": "setup", "file": "tests/test_other.py",
         "hotspots": [_hotspot("demo/parse.py", "parse", 2, 0.1)]},
    ]
    plan = discover_candidates(spec, profile, _manifest(), tmp_path)
    row = plan["opportunities"][0]
    assert row["tests"] == ["tests/test_demo.py"]
    assert row["tests_unspecific"] is False
    assert row["test_node_ids"] == ["tests/test_demo.py::test_parse"]
    ids = [f"tests/test_demo.py::test_{index}" for index in range(25)]
    profile["test_profiles"] = [
        {"node_id": node, "phase": "call", "file": "tests/test_demo.py",
         "hotspots": [_hotspot("demo/parse.py", "parse", 2, 0.01)]}
        for node in ids]
    capped = discover_candidates(spec, profile, _manifest(), tmp_path)["opportunities"][0]
    assert len(capped["test_node_ids"]) == 20
    assert capped["test_node_id_count"] == 25
    assert capped["test_node_ids_sha256"] == hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()
    profile["profiler_conflicts"] = [{"node_id": "tests/test_demo.py::test_parse", "phase": "call"}]
    conflicted = discover_candidates(spec, profile, _manifest(), tmp_path)
    assert any(item["code"] == "profiler_conflict" for item in conflicted["attribution_diagnostics"])


def test_dynamic_attribution_maps_staged_in_package_tests_to_source_paths(tmp_path):
    _write_source(tmp_path, "def parse(text):\n    return text\n")
    spec = _spec(tmp_path)
    source_test = "demo/tests/test_parse.py"
    staged_test = "_portlab_upstream_tests/" + source_test
    spec.tests = [source_test, "tests/test_other.py"]
    spec.contract = {"imports": {"modules": ["demo"]}}
    profile = _profile(0.4, 0.4, function="parse", line=1)
    profile["test_profiles"] = [{"node_id": staged_test + "::test_parse[with::separator]",
        "phase": "call", "file": staged_test, "hotspots": [_hotspot("demo/parse.py", "parse", 1, 0.2)]}]

    opportunity = discover_candidates(spec, profile, _manifest(), tmp_path)["opportunities"][0]

    assert opportunity["tests"] == [source_test]
    assert opportunity["test_node_ids"] == [source_test + "::test_parse[with::separator]"]


def test_stable_region_ids_are_distinct_for_duplicate_names(tmp_path):
    (tmp_path / "demo").mkdir()
    (tmp_path / "demo/parse.py").write_text("class A:\n    def work(self):\n        return 1\nclass B:\n    def work(self):\n        return 2\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_demo.py").write_text("from demo.parse import A\n")
    profile = {
        "hotspots": [_hotspot("demo/parse.py", "work", 2, 0.2),
                     _hotspot("demo/parse.py", "work", 5, 0.2)],
        "profile_total_seconds": 1.0,
        "workload_attribution": {"results": [
            {"id": "primary", "role": "primary", "samples_ns": [100_000_000] * 9,
             "profile": {"hotspots": [_hotspot("demo/parse.py", "work", 2, 0.2),
                                      _hotspot("demo/parse.py", "work", 5, 0.2)],
                         "profile_total_seconds": 1.0}},
            {"id": "fallback", "role": "regression", "samples_ns": [10_000_000] * 9,
             "profile": {"hotspots": [], "profile_total_seconds": 1.0}}]}}
    plan = discover_candidates(_spec(tmp_path), profile, _manifest(), tmp_path)
    ids = [_stable_region_id(row) for row in plan["opportunities"]]
    assert len(ids) == len(set(ids))
    assert all(row["id"].count("::") == 2 for row in plan["opportunities"])


@pytest.mark.parametrize("old_schema", ["discovery-v1", "discovery-v2"])
def test_stale_legacy_discovery_plan_is_replaced_by_current_planner(tmp_path, monkeypatch, old_schema):
    _write_source(tmp_path, "def parse(text):\n    return text\n")
    evidence = tmp_path / "runs/bundle"
    evidence.mkdir(parents=True)
    plan_path = evidence / "research-plan.json"
    plan_path.write_text(json.dumps({"schema": old_schema, "opportunities": []}))
    binding = evidence / "research-plan-binding.json"
    binding.write_text(json.dumps({"schema": old_schema, "plan_hash": "old"}))
    spec = SimpleNamespace(root=str(tmp_path), reference=".", workload="workloads.json",
                           package="demo", import_root=".", adapter={"modules": ["demo"]},
                           tests=["tests/test_demo.py"], source_hash="s", guide_hash="g",
                           configuration_hash="c", environment_lock={"sha256": "e"})
    store = SimpleNamespace(event=lambda *args, **kwargs: None, events=lambda *args: [])
    profile = _profile(0.4, 0.4)
    (tmp_path / "workloads.json").write_text(json.dumps({
        "schema_version": 1, "workloads": [
            {"id": "primary", "module": "demo.parse", "function": "parse", "role": "primary",
             "args": [], "kwargs": {}, "native_observation_module": "demo.parse",
             "native_calls_per_call": 1, "native_required": True, "projection": [], "case": "valid"},
            {"id": "fallback", "module": "demo.parse", "function": "parse", "role": "regression",
             "args": [], "kwargs": {}, "native_observation_module": "demo.parse",
             "native_calls_per_call": 0, "native_required": False, "projection": [], "case": "fallback"}]}))
    plan_binding = {"source_hash": "s", "guide_hash": "g", "configuration_hash": "c",
                    "workload_hash": "w", "environment_lock_hash": "e",
                    "profile_hash": "p", "schema": DISCOVERY_SCHEMA}
    evidence.joinpath("discovery-workloads.json").write_text((tmp_path / "workloads.json").read_text())
    calls = []
    def build_plan(*args, **kwargs):
        calls.append(args[1])
        return {"schema": DISCOVERY_SCHEMA, "controller_assigned": True,
                "decision_state": "no-positive-net-gain", "opportunities": [], "packets": []}
    monkeypatch.setattr('harness.project_profiling.build_plan', build_plan)
    discovery_evidence = dict(profile["workload_attribution"])
    discovery_evidence["complete"] = True
    prepared, blocked = _ensure_discovery_plan(spec, profile, evidence, store, "run", plan_binding,
        discovery_evidence=discovery_evidence)
    assert blocked is None
    assert prepared[0]["schema"] == DISCOVERY_SCHEMA
    assert all("writer_selected" not in row for row in calls[0]["opportunities"])
    assert list(evidence.glob("research-plan-stale-*.json"))
    reused, blocked = _ensure_discovery_plan(spec, profile, evidence, store, "run", plan_binding)
    assert blocked is None
    assert reused == prepared
    assert len(calls) == 1


def test_recorded_discovery_failure_outranks_a_missing_manifest(tmp_path):
    evidence = tmp_path / "runs/bundle"
    evidence.mkdir(parents=True)
    spec = SimpleNamespace(root=str(tmp_path), reference=".", workload="workloads.json",
                           package="demo", import_root=".", adapter={"modules": ["demo"]},
                           tests=["tests/test_demo.py"], source_hash="s", guide_hash="g",
                           configuration_hash="c", environment_lock={"sha256": "e"})
    (tmp_path / "workloads.json").write_text(json.dumps({
        "schema_version": 1, "workloads": [
            {"id": "primary", "module": "demo.parse", "function": "parse", "role": "primary",
             "args": [], "kwargs": {}, "native_observation_module": "demo.parse",
             "native_calls_per_call": 1, "native_required": True, "projection": [], "case": "valid"}]}))
    store = SimpleNamespace(event=lambda *args, **kwargs: None, events=lambda *args: [])
    plan_binding = {"source_hash": "s", "guide_hash": "g", "configuration_hash": "c",
                    "workload_hash": "w", "environment_lock_hash": "e",
                    "profile_hash": "p", "schema": DISCOVERY_SCHEMA}
    reason = "ValueError: at least one primary workload is required"
    prepared, blocked = _ensure_discovery_plan(spec, {}, evidence, store, "run", plan_binding,
        discovery_evidence={"complete": False, "reason": reason})
    assert prepared is None
    assert blocked["payload"]["blocker"]["code"] == "discovery-profile-failed"
    assert blocked["payload"]["blocker"]["reason"] == reason
    missing, missing_block = _ensure_discovery_plan(spec, {}, evidence, store, "run", plan_binding,
        discovery_evidence={"complete": True})
    assert missing is None
    assert missing_block["payload"]["blocker"]["code"] == "discovery-workloads-missing"


def test_terminal_payload_uses_packet_selection_states():
    estimate = {"schema": DISCOVERY_SCHEMA, "decision_state": "below-final-gate-estimate",
                "stop_reason": "compatible packet estimates cannot reach the 5% final gate",
                "opportunities": [{"id": "demo.py::parse::1"}]}
    assert _terminal_no_worthwhile_payload(
        {"workload_decision_state": "no-worthwhile-opportunity"}, estimate,
        "source", "frozen", {"workloads": []}) is None
    measured = {"schema": DISCOVERY_SCHEMA, "decision_state": "no-measured-primary-work",
                "stop_reason": "no measured primary time",
                "opportunities": [{"id": "demo.py::parse::1"}]}
    payload = _terminal_no_worthwhile_payload(
        {"workload_decision_state": "no-worthwhile-opportunity"}, measured,
        "source", "frozen", {"workloads": []})
    assert payload["reason"] == measured["stop_reason"]
    assert _terminal_no_worthwhile_payload(
        {"workload_decision_state": "no-worthwhile-opportunity"},
        {"schema": DISCOVERY_SCHEMA, "decision_state": "actionable", "opportunities": []},
        "source", "frozen", {}) is None
    assert _eligibility_inconsistency(
        {"schema": DISCOVERY_SCHEMA, "decision_state": "actionable", "tasks": []}, [])["blocker"]["code"] == "empty-actionable-queue"


def test_profile_collection_ignores_absolute_frames_outside_the_library(tmp_path):
    library = tmp_path / "pkg" / "mod.py"
    library.parent.mkdir()
    library.write_text("def value():\n    return 1\n")
    stats = SimpleNamespace(stats={
        (str(library), 1, "value"): (1, 4, 0.4, 0.5, {}),
        ("/usr/lib/python3.12/os.py", 10, "getcwd"): (1, 8, 0.2, 0.2, {}),
        ("{built-in}", 0, "len"): (1, 3, 0.1, 0.1, {}),
        ("<frozen importlib._bootstrap>", 0, "load"): (1, 1, 0.05, 0.05, {}),
    })

    rows = collect_profile_rows(stats, root=tmp_path)

    assert [row["function"] for row in rows["hotspots"]] == ["value"]
    assert rows["profile_total_seconds"] == pytest.approx(0.75)
    assert is_harness_frame("/usr/lib/python3.12/os.py") is False
    assert is_harness_frame(str(Path(is_harness_frame.__code__.co_filename))) is True
    library = tmp_path / "site" / "demo" / "mod.py"
    sibling = tmp_path / "site" / "pytest" / "hook.py"
    library.parent.mkdir(parents=True)
    sibling.parent.mkdir(parents=True)
    library.write_text("def value():\n    return 1\n")
    sibling.write_text("def hook():\n    return 1\n")
    narrowed = collect_profile_rows(SimpleNamespace(stats={
        (str(library), 1, "value"): (1, 2, 0.4, 0.4, {}),
        (str(sibling), 1, "hook"): (1, 2, 0.6, 0.6, {}),
    }), root=tmp_path / "site", keep_under=[tmp_path / "site" / "demo"])
    assert [row["function"] for row in narrowed["hotspots"]] == ["value"]
    assert narrowed["profile_total_seconds"] == pytest.approx(1.0)


def _layout_spec(package, import_root, modules, tests, roots, support, module_file=None, test_roots=None):
    adapter = {"test_roots": test_roots or []}
    if module_file:
        adapter["module_file"] = module_file
    else:
        adapter.update(package=package, modules=modules)
    return SimpleNamespace(package=package, import_root=import_root, adapter=adapter, tests=tests,
                           contract={"tests": {"roots": roots, "files": tests, "support_paths": support}})


def test_test_source_identity_does_not_swallow_an_import_package(tmp_path):
    (tmp_path / "parsimonious").mkdir()
    (tmp_path / "parsimonious/grammar.py").write_text("def parse(text):\n    return text\n")
    (tmp_path / "parsimonious/tests").mkdir()
    (tmp_path / "parsimonious/tests/test_grammar.py").write_text("def test_parse():\n    pass\n")
    (tmp_path / "parsimonious/tests/helpers.py").write_text("def helper():\n    return 1\n")
    (tmp_path / "parsimonious/test_utils.py").write_text("def helper():\n    return 1\n")
    package = _layout_spec("parsimonious", ".", ["parsimonious"],
                           ["parsimonious/tests/test_grammar.py"], ["parsimonious"],
                           ["parsimonious/tests/helpers.py"])
    assert source_classification(package, "parsimonious/grammar.py") is None
    assert is_library_source(package, "parsimonious/grammar.py") is True
    assert source_classification(package, "parsimonious/tests/test_grammar.py") == "explicit_test_file"
    assert source_classification(package, "parsimonious/tests/helpers.py") == "test_support_file"
    assert source_classification(package, "parsimonious/test_utils.py") == "test_named_file"
    (tmp_path / "src/widget").mkdir(parents=True)
    (tmp_path / "src/widget/parse.py").write_text("def parse(text):\n    return text\n")
    (tmp_path / "src/widget/tests").mkdir()
    (tmp_path / "src/widget/tests/test_parse.py").write_text("def test_parse():\n    pass\n")
    (tmp_path / "qa").mkdir()
    (tmp_path / "qa/check_case.py").write_text("def check_case():\n    pass\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_external.py").write_text("def test_external():\n    pass\n")
    src = _layout_spec("widget", "src", ["widget"], ["src/widget/tests/test_parse.py"],
                       ["src/widget", "qa"], [], test_roots=["tests"])
    assert is_library_source(src, "src/widget/parse.py") is True
    assert source_classification(src, "src/widget/tests/test_parse.py") == "explicit_test_file"
    assert source_classification(src, "tests/test_external.py") == "dedicated_test_directory"
    assert source_classification(src, "qa/check_case.py") == "external_test_root"
    (tmp_path / "alpha.py").write_text("def parse(text):\n    return text\n")
    single = _layout_spec(None, ".", [], [], ["qa"], [],
                          module_file="alpha.py")
    assert is_library_source(single, "alpha.py") is True
    assert source_classification(single, "qa/check_case.py") == "external_test_root"
    assert source_classification(single, "alpha.py") is None


def test_parsimonious_fixture_attributes_match_core_and_excludes_package_tests(tmp_path):
    grammar = tmp_path / "parsimonious" / "grammar.py"
    grammar.parent.mkdir()
    grammar.write_text(
        "class Node:\n"
        "    __slots__ = ('expr_name', 'full_text', 'start', 'end', 'children')\n"
        "    def __init__(self, expr_name, full_text, start, end, children=()):\n"
        "        self.expr_name = expr_name\n"
        "        self.full_text = full_text\n"
        "        self.start = start\n"
        "        self.end = end\n"
        "        self.children = children\n"
        "class Grammar:\n"
        "    def parse(self, text):\n"
        "        return self.match(text)\n"
        "    def match(self, text):\n"
        "        return self.match_core(text, 0)\n"
        "    def match_core(self, text, pos):\n"
        "        return self._uncached_match(text, pos)\n"
        "    def _uncached_match(self, text, pos):\n"
        "        return Node('literal', text, pos, pos + len(text), ())\n")
    tests = tmp_path / "parsimonious" / "tests"
    tests.mkdir()
    (tests / "test_grammar.py").write_text("def test_parse():\n    pass\n")
    lines = {line.split("(")[0].split()[-1]: number
             for number, line in enumerate(grammar.read_text().splitlines(), 1)
             if line.startswith("    def ")}
    spec = _layout_spec("parsimonious", ".", ["parsimonious"],
                        ["parsimonious/tests/test_grammar.py"], ["parsimonious"], [])
    profile = {"hotspots": [
        _hotspot("parsimonious/grammar.py", "match_core", lines["match_core"], 0.7),
        _hotspot("parsimonious/grammar.py", "_uncached_match", lines["_uncached_match"], 0.2),
        _hotspot("parsimonious/tests/test_grammar.py", "test_parse", 1, 0.4)],
        "profile_total_seconds": 2.0,
        "workload_attribution": {"results": [
            {"id": "primary", "role": "primary", "samples_ns": [100_000_000] * 9,
             "profile": {"hotspots": [
                 _hotspot("parsimonious/grammar.py", "match_core", lines["match_core"], 0.5),
                 _hotspot("parsimonious/grammar.py", "_uncached_match", lines["_uncached_match"], 0.1),
                 _hotspot("parsimonious/tests/test_grammar.py", "test_parse", 1, 0.2)],
              "profile_total_seconds": 1.0}},
            {"id": "fallback", "role": "regression", "samples_ns": [10_000_000] * 9,
             "profile": {"hotspots": [], "profile_total_seconds": 1.0}}]}}
    inventory = discover_candidates(spec, profile, _manifest(), tmp_path)
    assert inventory["decision_state"] == "inventory-ready"
    assert {row["qualname"] for row in inventory["opportunities"]} >= {"Grammar.match_core", "Grammar._uncached_match"}
    excluded = [row for row in inventory["attribution_diagnostics"] if row["code"] == "excluded_test_source"]
    assert excluded
    assert {row["classification_reason"] for row in excluded} == {"explicit_test_file"}
    sampled = add_sampled_inventory(spec, inventory, {"results": [{
        "role": "primary",
        "discovery_profile": {"py_spy": {"repetitions": [{
            "python_function_samples": {
                "parsimonious/tests/test_grammar.py::test_parse:1": 4,
                f"parsimonious/grammar.py::parse:{lines['parse']}": 3}}]}}}]}, tmp_path)
    assert any(row["qualname"] == "Grammar.parse" for row in sampled["opportunities"])
    assert any(row["code"] == "excluded_test_source" and row.get("sample_count") == 4
               for row in sampled["attribution_diagnostics"])
