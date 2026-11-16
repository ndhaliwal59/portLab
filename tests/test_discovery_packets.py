import json
import copy
from types import SimpleNamespace

import pytest

from harness.discovery import (_candidate_units, build_plan, complete_link_clusters,
                                  inspect_source)
from harness.project_benchmark import monitor_discovery_call
from harness.project_analysis import parse_discovery_py_spy_raw
from harness.project_workflow import _writer_prompt_context, _write_discovery_prompt_evidence


def _profile(tmp_path):
    source = tmp_path / "ref" / "pkg"
    source.mkdir(parents=True)
    (source / "mod.py").write_text("def loop(n):\n    total = 0\n    for i in range(n):\n        total += i\n    return total\n\ndef other(n):\n    return loop(n)\n")
    rows = []
    for ident, name in (("a", "loop"), ("b", "other")):
        rows.append({"id": ident, "file": "pkg/mod.py", "qualname": name, "line": 1,
            "workloads": [{"id": "w1", "exclusive_seconds": .2, "calls": 4},
                          {"id": "w2", "exclusive_seconds": .1, "calls": 2},
                          {"id": "w3", "exclusive_seconds": .05, "calls": 1}]})
    return SimpleNamespace(root=str(tmp_path), reference="ref"), {"opportunities": rows}


def _workload_evidence():
    ids = [f"w{i}" for i in range(1, 4)]
    repetitions = [{"sample_count": 1000, "python_samples": 1000, "native_samples": 0,
        "python_function_samples": {"pkg/mod.py::loop:3": 1000}} for _ in range(5)]
    return {"complete": True, "fingerprint": "wf", "environment_fingerprint": "env",
        "policy_fingerprint": "policy", "workloads": [
            {"id": wid, "role": "primary", "weight": 1} for wid in ids],
        "results": [{"id": wid, "role": "primary", "source": f"source-{wid}",
            "samples_ns": [1_000_000_000] * 5,
            "discovery_profile": {"complete": True, "edges": [],
                "py_spy": {"repetitions": repetitions}}} for wid in ids]}


def test_complete_link_clustering_is_deterministic_and_uses_threshold():
    vectors = {"a": {"x": 1, "y": 0}, "b": {"x": .99, "y": .01}, "c": {"x": .98, "y": .02},
               "z": {"q": 1}}
    assert complete_link_clusters(vectors) == [["a", "b", "c"], ["z"]]


def test_unit_formation_emits_function_class_module_and_recursive_subtree():
    rows = [{"id": "a", "file": "pkg/mod.py", "qualname": "Thing.first", "line": 1,
             "workloads": [{"id": "w1", "exclusive_seconds": 1}]},
            {"id": "b", "file": "pkg/mod.py", "qualname": "Thing.second", "line": 5,
             "workloads": [{"id": "w1", "exclusive_seconds": .5}]}]
    edges = [{"caller": "pkg/mod.py::Thing.first:1", "callee": "pkg/mod.py::Thing.second:5"},
             {"caller": "pkg/mod.py::Thing.second:5", "callee": "pkg/mod.py::Thing.first:1"}]
    units = _candidate_units(rows, 1, {"a", "b"}, edges)
    kinds = {kind for kind, _, _ in units}
    assert kinds == {"function", "class", "module", "subtree"}
    recursive = next(rows for kind, rows, _ in units if kind == "subtree")
    assert {row["id"] for row in recursive} == {"a", "b"}


def test_correlation_does_not_form_subtrees_with_fewer_than_three_sources():
    rows = [{"id": "a", "file": "x.py", "qualname": "a", "workloads": []},
            {"id": "b", "file": "y.py", "qualname": "b", "workloads": []}]
    assert all(kind != "subtree" for kind, _, _ in _candidate_units(rows, 2, {"a", "b"}))


@pytest.mark.parametrize("source, shape, hazards", [
    ("def f(x):\n    for i in range(x):\n        eval(str(i))\n    return getattr(x, 'name')\n",
     "numeric-loop", ["dynamic-attribute", "eval"]),
    ("def f(text):\n    return text.strip().split(',')\n", "string-dict", []),
    ("def f(callback, values):\n    return [callback(value) for value in values]\n",
     "object-heavy", ["callback"]),
])
def test_source_shape_and_hazards_are_bounded(tmp_path, source, shape, hazards):
    path = tmp_path / "source.py"
    path.write_text(source)
    result = inspect_source(path)
    assert result["shape"] == shape
    assert result["hazards"] == hazards


def test_source_inspection_resolves_nested_function_span_and_encoding(tmp_path):
    path = tmp_path / "source.py"
    path.write_bytes(b"# coding: latin-1\ndef outer():\n    eval('caf\xe9')\n"
                     b"    def inner(values):\n        return [int(value) for value in values]\n")
    result = inspect_source(path, "outer.<locals>.inner")
    assert result["shape"] == "numeric-loop"
    assert result["hazards"] == []
    assert (result["line"], result["end_line"]) == (4, 5)


def test_unresolved_source_blocks_instead_of_claiming_no_gain(tmp_path):
    spec, profile = _profile(tmp_path)
    profile["opportunities"][0]["qualname"] = "missing"
    plan = build_plan(spec, profile, _workload_evidence(),
        calibration={"complete": True, "costs": {"ffi_seconds": 0}}, dependency_fingerprint="deps")
    assert plan["decision_state"] == "blocked"
    assert plan["blocker"]["code"] == "source-evidence-incomplete"


def test_property_getter_and_setter_keep_distinct_source_identities(tmp_path):
    spec, profile = _profile(tmp_path)
    source = tmp_path / "ref/pkg/mod.py"
    source.write_text('''class Cache:
    @property
    def size(self):
        return self._size
    @size.setter
    def size(self, value):
        if value < 0:
            raise ValueError(value)
        self._size = value
''')
    profile["opportunities"] = [{
        "id": f"pkg/mod.py::Cache.size::{line}", "file": "pkg/mod.py",
        "qualname": "Cache.size", "function": "size", "line": line,
        "workloads": [],
    } for line in (3, 6)]
    evidence = _workload_evidence()
    for row in evidence["results"]:
        for sample in row["discovery_profile"]["py_spy"]["repetitions"]:
            sample["python_function_samples"] = {
                "pkg/mod.py::size:4": 500, "pkg/mod.py::size:9": 500}
    plan = build_plan(spec, profile, evidence,
        calibration={"complete": True, "costs": {"ffi_seconds": 0}},
        dependency_fingerprint="deps")
    getter, setter = plan["opportunities"]
    assert getter["id"] == "pkg/mod.py::Cache.size::3"
    assert (getter["line"], getter["end_line"]) == (3, 4)
    assert getter["hazards"] == []
    assert setter["id"] == "pkg/mod.py::Cache.size::6"
    assert (setter["line"], setter["end_line"]) == (6, 9)
    assert setter["hazards"] == ["control-exception"]
    assert "unresolved-source" in inspect_source(source, "Cache.size", lineno=99)["hazards"]


def test_incomplete_calibration_blocks_instead_of_claiming_no_gain(tmp_path):
    spec, profile = _profile(tmp_path)
    plan = build_plan(spec, profile, {"complete": True, "workloads": []},
        calibration={"complete": False}, dependency_fingerprint="deps")
    assert plan["schema"] == "discovery-v4"
    assert plan["decision_state"] == "blocked"
    assert plan["blocker"]["code"] == "crossing-calibration-incomplete"


def test_ranks_packets_and_emits_conflicts_and_stable_ids(tmp_path):
    spec, profile = _profile(tmp_path)
    evidence = _workload_evidence()
    calibration = {"complete": True, "costs": {"ffi_seconds": 0.00001,
        "conversion_seconds": {"default": 0.00001}}}
    plan = build_plan(spec, profile, evidence, calibration=calibration,
                      dependency_fingerprint="deps")
    assert plan["schema"] == "discovery-v4"
    assert plan["decision_state"] == "actionable"
    selected = [row for row in plan["packets"] if row.get("selection") == "selected"]
    assert selected
    assert selected[0]["unit_kind"] in {"function", "class", "module", "subtree"}
    assert selected[0]["conflict_groups"]
    assert all(not (set(left["member_ids"]) & set(right["member_ids"]))
               for index, left in enumerate(selected) for right in selected[index + 1:])
    again = build_plan(spec, profile, evidence, calibration=calibration,
                       dependency_fingerprint="deps")
    assert [row["id"] for row in plan["packets"]] == [row["id"] for row in again["packets"]]


def test_uniform_short_capture_preserves_ranking_when_sample_shares_match(tmp_path):
    spec, profile = _profile(tmp_path)
    detailed = _workload_evidence()
    quick = copy.deepcopy(detailed)
    for row in quick["results"]:
        repetition = copy.deepcopy(row["discovery_profile"]["py_spy"]["repetitions"][0])
        for field in ("sample_count", "python_samples", "native_samples"):
            repetition[field] //= 5
        repetition["python_function_samples"] = {
            key: count // 5 for key, count in repetition["python_function_samples"].items()}
        row["discovery_profile"]["py_spy"]["repetitions"] = [repetition]
    calibration = {"complete": True, "costs": {"ffi_seconds": 0.00001,
        "conversion_seconds": {"default": 0.00001}}}
    detailed_plan = build_plan(spec, profile, detailed, calibration=calibration,
                               dependency_fingerprint="deps")
    quick_plan = build_plan(spec, profile, quick, calibration=calibration,
                            dependency_fingerprint="deps")
    assert [row["id"] for row in quick_plan["packets"]] == [
        row["id"] for row in detailed_plan["packets"]]
    assert [row["gain_estimate_seconds"] for row in quick_plan["packets"]] == [
        row["gain_estimate_seconds"] for row in detailed_plan["packets"]]


def test_packet_cache_requires_all_fingerprints_and_explicit_outcome(tmp_path):
    spec, profile = _profile(tmp_path)
    evidence = _workload_evidence()
    calibration = {"complete": True, "costs": {"ffi_seconds": 0}}
    initial = build_plan(spec, profile, evidence, calibration=calibration,
                         dependency_fingerprint="deps")
    packet = next(p for p in initial["packets"] if p["selection"] == "selected")
    receipt = {key: packet[key] for key in ("id", "code_fingerprint", "dependency_fingerprint",
        "workload_fingerprint", "environment_fingerprint", "policy_fingerprint")}
    receipt.update(packet_id=receipt.pop("id"), outcome="accepted")
    cached = build_plan(spec, profile, evidence, calibration=calibration,
                        dependency_fingerprint="deps", cached_receipts=[receipt])
    assert cached["decision_state"] == "all-cached"
    receipt["workload_fingerprint"] = "stale"
    stale = build_plan(spec, profile, evidence, calibration=calibration,
                       dependency_fingerprint="deps", cached_receipts=[receipt])
    assert stale["decision_state"] == "actionable"


def test_monitoring_records_only_bounded_shapes_and_edges(tmp_path):
    path = tmp_path / "monitored.py"
    path.write_text("def child(values):\n    return len(values)\ndef caller(values):\n    return child(values)\n")
    import importlib.util
    import sys
    spec = importlib.util.spec_from_file_location("monitored", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["monitored"] = module
    spec.loader.exec_module(module)
    result, evidence = monitor_discovery_call(lambda: module.caller([1, 2, 3]), tmp_path)
    assert result == 3
    if sys.version_info >= (3, 12):
        assert evidence["complete"] is True
        assert any(edge["callee"].endswith("child:1") for edge in evidence["edges"])
        assert evidence["arguments"]["monitored.py::caller:3"]["values"] == {
            "type": "builtins.list", "size": "1-8", "items": ["builtins.int"]}
        assert '"value":' not in json.dumps(evidence)
    else:
        assert evidence["complete"] is False


def test_writer_prompt_handoff_preserves_ranked_packet_context():
    packet = {"id": "packet-1", "unit_kind": "subtree", "rank": 1,
        "members": [{"file": "pkg/mod.py", "qualname": "loop", "line": 1}],
        "gain_estimate_seconds": 1.2, "assumptions": ["numeric-loop estimated at 10x"],
        "hazards": [], "restrictions": [], "workload_evidence": [{"workload_id": "w1"}],
        "conflict_groups": ["file:pkg/mod.py"], "selection": "selected"}
    opportunity = {"id": "m1", "file": "pkg/mod.py", "qualname": "loop",
        "writer_selected": True}
    plan = {"schema": "discovery-v3", "packets": [packet]}
    _, opportunities, packets = _writer_prompt_context({}, [opportunity], plan)
    assert opportunities[0]["id"] == "m1"
    assert packets == [packet]


def test_writer_handoff_bounds_large_discovery_evidence_and_keeps_files(tmp_path):
    opportunities = [{"id": f"member-{i}", "file": "pkg/mod.py", "qualname": f"f{i}",
        "workloads": [{"id": f"w{j}", "calls": j} for j in range(394)]} for i in range(20)]
    packet = {"id": "packet-large", "selection": "selected", "rank": 1,
        "member_ids": [row["id"] for row in opportunities],
        "workload_evidence": [{"workload_id": f"w{j}", "net_gain_seconds": j / 1000}
                              for j in range(394)],
        "sampled_argument_shapes": {f"w{j}:pkg/mod.py::f0:1": {"n": {"type": "builtins.int"}}
                                    for j in range(394)},
        "sampled_return_shapes": {"w393:pkg/mod.py::f0:1": {"type": "builtins.int"}}}
    plan = {"packets": [packet]}
    context = _writer_prompt_context({}, opportunities, plan)
    assert len(json.dumps(context).encode()) < 12_000
    assert context[2][0]["rank"] == 1
    assert len(context[2][0]["workload_evidence"]) == 3
    bundle = tmp_path / "runs/bundle"
    _write_discovery_prompt_evidence(bundle, opportunities, plan)
    index = json.loads((bundle / "discovery-evidence/index.json").read_text())
    member = json.loads((bundle / "discovery-evidence" / index["members"]["member-0"]).read_text())
    member_root = bundle / "discovery-evidence" / index["members"]["member-0"]
    restored = [row for name in member["workload_files"]
                for row in json.loads((member_root.parent / name).read_text())]
    assert restored == opportunities[0]["workloads"]
    packet_root = bundle / "discovery-evidence" / index["packets"][packet["id"]]
    detail = json.loads(packet_root.read_text())
    workload = json.loads((packet_root.parent / detail["workload_files"]["w393"]).read_text())
    assert workload["measurement"] == packet["workload_evidence"][-1]
    assert workload["sampled_argument_shapes"]["pkg/mod.py::f0:1"] == {"n": {"type": "builtins.int"}}
    assert workload["sampled_return_shapes"]["pkg/mod.py::f0:1"] == {"type": "builtins.int"}
    assert all(path.stat().st_size < 262_144 for path in bundle.rglob("*.json"))


def test_py_spy_evidence_excludes_startup_and_separates_native_time():
    raw = (b"startup.py:import 999\n"
           b"bench.py:discovery_timed_region;loop (library.py:3) 800\n"
           b"bench.py:discovery_timed_region;loop (library.py:3);native (module.so) 250\n")
    assert parse_discovery_py_spy_raw(raw) == {"python_samples": 800, "native_samples": 250,
        "unclassified_samples": 0, "sample_count": 1050,
        "python_function_samples": {"library.py::loop:3": 800}}


def test_py_spy_uses_executing_leaf_with_libc_and_native_callers():
    prefix = b"0x123 (libc.so.6);discovery_timed_region (bench.py:4);"
    raw = (prefix + b"join (python3.12);loop (library.py:3) 239\n" +
           prefix + b"loop (library.py:3);_sre_SRE_Pattern_match (python3.12) 30\n" +
           prefix + b"loop (library.py:3);native (module.so) 4\n" +
           prefix + b"unknown 2\n")
    assert parse_discovery_py_spy_raw(raw) == {
        "python_samples": 239, "native_samples": 34, "unclassified_samples": 2,
        "sample_count": 275, "python_function_samples": {"library.py::loop:3": 239}}


def test_mixed_packet_keeps_acceleration_credit_for_classified_members(tmp_path):
    spec, profile = _profile(tmp_path)
    evidence = _workload_evidence()
    plan = build_plan(spec, profile, evidence,
        calibration={"complete": True, "costs": {"ffi_seconds": 0}},
        dependency_fingerprint="deps")
    module = next(p for p in plan["packets"] if p["unit_kind"] == "module")
    loop = next(p for p in plan["packets"] if p["member_ids"] == ["a"])
    assert module["gain_estimate_seconds"] == loop["gain_estimate_seconds"] == pytest.approx(2.7)


def test_anonymous_leaf_samples_are_attributed_to_their_source_owner(tmp_path):
    spec, profile = _profile(tmp_path)
    (tmp_path / "ref/pkg/mod.py").write_text(
        "def loop(n):\n    return sum(i for i in range(n))\n\n\n\n\n"
        "def other(n):\n    return loop(n)\n")
    evidence = _workload_evidence()
    for row in evidence["results"]:
        for repetition in row["discovery_profile"]["py_spy"]["repetitions"]:
            repetition["python_function_samples"] = {"pkg/mod.py::<genexpr>:2": 1000}
    plan = build_plan(spec, profile, evidence,
        calibration={"complete": True, "costs": {"ffi_seconds": 0}},
        dependency_fingerprint="deps")
    assert plan["decision_state"] == "actionable"
    assert plan["sampling_attribution"]["library_python_samples"] == 15000


def test_unmapped_python_sampling_blocks_instead_of_claiming_no_gain(tmp_path):
    spec, profile = _profile(tmp_path)
    evidence = _workload_evidence()
    for row in evidence["results"]:
        for repetition in row["discovery_profile"]["py_spy"]["repetitions"]:
            repetition["python_function_samples"] = {"missing.py::loop:3": 1000}
    plan = build_plan(spec, profile, evidence,
        calibration={"complete": True, "costs": {"ffi_seconds": 0}},
        dependency_fingerprint="deps")
    assert plan["decision_state"] == "blocked"
    assert plan["blocker"]["code"] == "source-sampling-evidence-incomplete"


@pytest.mark.parametrize("decorated", [False, True])
def test_packet_costs_only_convert_the_actual_boundary_values(tmp_path, decorated):
    spec, profile = _profile(tmp_path)
    if decorated:
        source = tmp_path / "ref/pkg/mod.py"
        source.write_text("def passthrough(f): return f\n\n@passthrough\n" + source.read_text())
    loop_key = "pkg/mod.py::loop:" + ("3" if decorated else "1")
    other_key = "pkg/mod.py::other:" + ("10" if decorated else "7")
    evidence = _workload_evidence()
    for row in evidence["results"]:
        row["discovery_profile"].update({
            "calls": {loop_key: 10, other_key: 1},
            "edges": [{"caller": other_key, "callee": loop_key, "calls": 10}],
            "arguments": {
                loop_key: {"n": {"type": "builtins.int"}},
                other_key: {"n": {"type": "builtins.str"}}},
            "returns": {other_key: {"type": "builtins.str"}}})
    plan = build_plan(spec, profile, evidence,
        calibration={"complete": True, "costs": {"ffi_seconds": .001,
            "conversion_seconds": {"builtins.int": .002, "builtins.str": .003}}},
        dependency_fingerprint="deps")
    module = next(p for p in plan["packets"] if p["unit_kind"] == "module")
    loop = next(p for p in plan["packets"] if p["member_ids"] == ["a"])
    assert all(w["crossing_calls"] == 1 and w["crossing_cost_seconds"] == pytest.approx(.007)
               for w in module["workload_evidence"])
    assert all(w["crossing_calls"] == 10 and w["crossing_cost_seconds"] == pytest.approx(.03)
               for w in loop["workload_evidence"])

