import copy
import math
import pytest

from harness.config import load_config
from harness.performance import compare
from harness.performance_worker import CIDR_MERGE, EUI48, suite, suite_hash


def evidence(values=(100, 100, 100)):
    return {"passed": True, "behavior": {"passed": True}, "build_mode": "release", "suite_hash": "cases",
            "benchmark_hash": "worker", "machine": "same", "settings": {"samples": 9},
            "cases": [{"name": str(i), "native_samples_ns": [v] * 9, "upstream_samples_ns": [100] * 9} for i, v in enumerate(values)]}


def test_gate_requires_improvement_and_rejects_individual_regression():
    policy = load_config()["performance"]
    assert compare(evidence(), evidence((50, 50, 50)), policy)["passed"]
    assert not compare(evidence(), evidence(), policy)["passed"]
    regression = compare(evidence(), evidence((10, 10, 150)), policy)
    assert regression["geomean_speedup"] > 2
    assert regression["regressions"] == ["2"] and not regression["passed"]


def test_reference_normalization_rejects_machine_wide_apparent_gain():
    candidate = evidence((50, 50, 50))
    for c in candidate["cases"]:
        c["upstream_samples_ns"] = [50] * 9
    comparison = compare(evidence(), candidate, load_config()["performance"])
    assert comparison["geomean_speedup"] == pytest.approx(2)
    assert comparison["normalized_geomean_speedup"] == pytest.approx(1)
    assert not comparison["passed"]


@pytest.mark.parametrize("mutation", [
    lambda r: r.update(suite_hash="changed"),
    lambda r: r.update(benchmark_hash="changed"),
    lambda r: r.update(machine="other"),
    lambda r: r.update(build_mode="debug"),
    lambda r: r.update(behavior={"passed": False}),
    lambda r: r["cases"].pop(),
    lambda r: r["cases"][0]["native_samples_ns"].pop(),
    lambda r: r["cases"][0]["native_samples_ns"].__setitem__(0, math.nan),
])
def test_incomparable_or_invalid_evidence_is_rejected(mutation):
    candidate = evidence()
    mutation(candidate)
    with pytest.raises(ValueError):
        compare(evidence(), candidate, load_config()["performance"])


def test_workloads_cover_every_eui48_function_without_duplicate_ids():
    import json
    from harness.runtime import ROOT
    declared = json.loads((ROOT / "docs/analysis/api_map.json").read_text())["netaddr.strategy.eui48"]["entries"]
    assert {e["name"] for e in declared if e["kind"] == "function"} == {c["function"] for c in EUI48}
    assert len({c["name"] for c in EUI48}) == len(EUI48)
    assert len(suite_hash("netaddr.strategy.eui48")) == 64
    with pytest.raises(ValueError, match="no reviewed"):
        suite("unsupported")


def test_cidr_merge_suite_is_bounded_and_covers_function_scales():
    assert {c["function"] for c in suite("netaddr.ip")} == {"cidr_merge"}
    assert len({c["name"] for c in CIDR_MERGE}) == len(CIDR_MERGE)
    args = {c["name"]: c["args"][0] for c in CIDR_MERGE}
    assert len(args["cidr_merge/adjacent-256"]) == 256
    assert len(args["cidr_merge/sparse-512"]) == 512
    assert len(args["cidr_merge/overlapping-256"]) == 256
    assert len(suite_hash("netaddr.ip")) == 64
