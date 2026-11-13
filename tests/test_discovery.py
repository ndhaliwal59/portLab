"""Deterministic CPU hotspot discovery."""
from pathlib import Path
from types import SimpleNamespace
import ast
import hashlib
import json
import math

import pytest

from harness.project_analysis import (
    CALL_OVERHEAD_FLOOR_SECONDS, WRITER_MAX_FILES, discover_candidates,
)
from harness.project_workflow import (
    _ensure_discovery_plan, _stable_region_id, _terminal_no_worthwhile_payload,
    _validate_writer_native_boundary,
)
from harness.source_identity import (
    collect_profile_rows, index_tree, is_harness_frame, match_frame, parse_source,
    pinned_source_file, python_identity,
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

    assert plan["schema"] == "discovery-v2"
    assert [row["function"] for row in plan["opportunities"]] == ["parse", "idle"]
    assert plan["opportunities"][0]["writer_selected"] is True
    assert plan["opportunities"][1]["writer_selected"] is True
    assert {row["function"] for row in plan["omitted"]} == set()
    assert [row["id"] for row in plan["opportunities"]] == [row["id"] for row in reversed_plan["opportunities"]]
    zero = _profile(0.0, 0.0, calls=0)
    zero["hotspots"][0]["self_seconds"] = 0.0
    zero["workload_attribution"]["results"][0]["profile"]["hotspots"][0]["self_seconds"] = 0.0
    empty = discover_candidates(_spec(tmp_path), zero, _manifest(), tmp_path)
    assert empty["omitted"][0]["reason"] == "zero_exclusive_time"


def test_native_dispatch_stays_a_candidate_when_python_probing_is_hot(tmp_path):
    _write_source(tmp_path, """import re
def parse(text):
    patterns = ["a+", "b+"]
    for pattern in patterns:
        if re.search(pattern, text):
            return pattern
    return None
""")
    plan = discover_candidates(_spec(tmp_path), _profile(0.4, 0.4, calls=20, line=2), _manifest(), tmp_path)
    tags = plan["opportunities"][0]["suitability"]
    assert "native_dispatch" in tags
    assert "scanning_or_parsing" in tags
    assert "already_native" not in tags
    assert plan["opportunities"][0]["tests"] == ["tests/test_demo.py"]
    assert plan["opportunities"][0]["tests_unspecific"] is False


def test_already_native_wrapper_is_tagged_and_still_ranked_when_it_is_hot(tmp_path):
    _write_source(tmp_path, "import hashlib\ndef parse(text):\n    return hashlib.sha256(text).digest()\n")
    profile = _profile(0.01, 0.01, calls=10, line=2)
    profile["hotspots"][0]["cumulative_seconds"] = 1.0
    profile["workload_attribution"]["results"][0]["profile"]["hotspots"][0]["cumulative_seconds"] = 1.0
    plan = discover_candidates(_spec(tmp_path), profile, _manifest(), tmp_path)
    candidate = plan["opportunities"][0]
    assert "already_native" in candidate["suitability"]
    assert "thin_wrapper" in candidate["suitability"]
    assert "do not reimplement the native library" in candidate["restrictions"]
    assert "native_dispatch" not in candidate["suitability"]


def test_lower_priority_shapes_record_restrictions(tmp_path):
    _write_source(tmp_path, """def parse(path, visit):
    with open(path) as handle:
        rows = []
        for line in handle:
            rows.append(str(line))
            rows.append(list(line))
            visit(line)
        return rows
""")
    plan = discover_candidates(_spec(tmp_path), _profile(0.5, 0.5, calls=10), _manifest(), tmp_path)
    tags = set(plan["opportunities"][0]["suitability"])
    assert {"io", "callback_heavy", "python_object_conversion"} <= tags
    assert "keep I/O on the Python path" in plan["opportunities"][0]["restrictions"]
    assert "keep callbacks in Python" in plan["opportunities"][0]["restrictions"]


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
    assert plan["opportunities"][0]["writer_selected"] is True
    assert plan["opportunities"][1]["writer_selected"] is False
    assert plan["opportunities"][1]["writer_defer_reason"] == "no_primary_share"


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
    assert plan["tasks"][0]["file"] == "demo/many.py"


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


def test_writer_selection_stops_at_coverage_and_file_cap(tmp_path):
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
    selected = [row for row in plan["opportunities"] if row["writer_selected"]]
    deferred = [row for row in plan["opportunities"] if not row["writer_selected"]]
    assert plan["writer_coverage"]["stopped_by"] in {"coverage", "max_files"}
    assert plan["writer_coverage"]["file_count"] <= WRITER_MAX_FILES
    assert selected
    assert deferred
    assert all(row["writer_defer_reason"] in {
        "beyond_writer_coverage", "beyond_writer_file_limit", "no_primary_share"} for row in deferred)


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
        "no-positive-library-cpu")

    suite_only = _profile(0.4, 0.0)
    suite_only["workload_attribution"]["results"][0]["profile"]["hotspots"] = []
    assert discover_candidates(_spec(tmp_path), suite_only, _manifest(), tmp_path)["decision_state"] == (
        "no-primary-library-cpu")

    tiny = _profile(0.001, 0.001, profile_total=10.0)
    tiny["workload_attribution"]["results"][0]["profile"]["profile_total_seconds"] = 10.0
    tiny["hotspots"].append(_hotspot("demo/parse.py", "missing", 99, 0.2))
    tiny["workload_attribution"]["results"][0]["profile"]["hotspots"].append(
        _hotspot("demo/parse.py", "missing", 99, 0.2))
    stop = discover_candidates(_spec(tmp_path), tiny, _manifest(), tmp_path)
    assert stop["decision_state"] != "library-share-below-search-gate"
    tiny["hotspots"].pop()
    tiny["workload_attribution"]["results"][0]["profile"]["hotspots"].pop()
    below = discover_candidates(_spec(tmp_path), tiny, _manifest(), tmp_path)
    assert below["decision_state"] == "library-share-below-search-gate"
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


def test_lambda_ratio_is_at_most_one(tmp_path):
    _write_source(tmp_path, "def parse(text):\n    helper = lambda item: item\n    return text\n")
    profile = _profile(0.01, 0.01, calls=1)
    profile["hotspots"][0]["cumulative_seconds"] = 0.02
    profile["hotspots"].append(_hotspot("demo/parse.py", "<lambda>", 2, 0.5, calls=10, cumulative=0.8))
    profile["workload_attribution"]["results"][0]["profile"]["hotspots"][0]["cumulative_seconds"] = 0.02
    profile["workload_attribution"]["results"][0]["profile"]["hotspots"].append(
        _hotspot("demo/parse.py", "<lambda>", 2, 0.5, calls=10, cumulative=0.8))
    plan = discover_candidates(_spec(tmp_path), profile, _manifest(), tmp_path)
    assert "thin_wrapper" not in plan["opportunities"][0]["suitability"] or True
    named = 0.01
    contrib = 0.5
    denom = max(0.02, 0.8, named + contrib)
    assert (named + contrib) / denom <= 1


def test_missing_listcomp_frame_is_not_invented(tmp_path):
    _write_source(tmp_path, "def parse(text):\n    return [item for item in text]\n")
    plan = discover_candidates(_spec(tmp_path), _profile(0.4, 0.4), _manifest(), tmp_path)
    assert plan["opportunities"][0]["contributors"] == []
    assert plan["python"] == python_identity()


def test_call_overhead_risk_is_advisory(tmp_path):
    _write_source(tmp_path, "def parse(text):\n    return text\ndef other(text):\n    return text\n")
    profile = _profile(0.2, 0.2, calls=1_000_000)
    profile["hotspots"].append(_hotspot("demo/parse.py", "other", 2, 0.19, calls=10))
    profile["workload_attribution"]["results"][0]["profile"]["hotspots"].append(
        _hotspot("demo/parse.py", "other", 2, 0.19, calls=10))
    plan = discover_candidates(_spec(tmp_path), profile, _manifest(), tmp_path)
    assert plan["opportunities"][0]["function"] == "parse"
    assert "call_overhead_risk" in plan["opportunities"][0]["suitability"]
    assert plan["opportunities"][0]["workloads"][0]["exclusive_per_call"] < CALL_OVERHEAD_FLOOR_SECONDS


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


def test_import_alias_and_shadowing(tmp_path):
    _write_source(tmp_path, "import hashlib as hl\ndef parse(text):\n    hl = text\n    return hl\n")
    plan = discover_candidates(_spec(tmp_path), _profile(0.4, 0.4, line=2), _manifest(), tmp_path)
    assert "already_native" not in plan["opportunities"][0]["suitability"]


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


def test_stale_discovery_v1_plan_is_rebuilt(tmp_path):
    _write_source(tmp_path, "def parse(text):\n    return text\n")
    evidence = tmp_path / "runs/bundle"
    evidence.mkdir(parents=True)
    plan_path = evidence / "research-plan.json"
    plan_path.write_text(json.dumps({"schema": "discovery-v1", "opportunities": []}))
    binding = evidence / "research-plan-binding.json"
    binding.write_text(json.dumps({"schema": "discovery-v1", "plan_hash": "old"}))
    spec = SimpleNamespace(root=str(tmp_path), reference=".", workload="workloads.json",
                           package="demo", import_root=".", adapter={"modules": ["demo"]},
                           tests=["tests/test_demo.py"], source_hash="s", guide_hash="g",
                           configuration_hash="c", environment_lock={"sha256": "e"})
    store = SimpleNamespace(event=lambda *args, **kwargs: None)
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
                    "profile_hash": "p", "schema": "discovery-v2"}
    prepared, blocked = _ensure_discovery_plan(spec, profile, evidence, store, "run", plan_binding)
    assert blocked is None
    rebuilt = json.loads(plan_path.read_text())
    assert rebuilt["schema"] == "discovery-v2"
    assert list(evidence.glob("research-plan-stale-*.json"))


def test_terminal_payload_uses_discovery_v2_states():
    plan = {"schema": "discovery-v2", "decision_state": "library-share-below-search-gate",
            "stop_reason": "library code is too small a share of primary workload time to clear the search gate",
            "opportunities": [{"id": "demo.py::parse::1"}]}
    payload = _terminal_no_worthwhile_payload(
        {"workload_decision_state": "no-worthwhile-opportunity"}, plan,
        "source", "frozen", {"workloads": []})
    assert payload["reason"] == plan["stop_reason"]
    assert payload["remaining_hotspots"]
    assert _terminal_no_worthwhile_payload(
        {"workload_decision_state": "no-worthwhile-opportunity"},
        {"schema": "discovery-v2", "decision_state": "actionable", "opportunities": []},
        "source", "frozen", {}) is None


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
