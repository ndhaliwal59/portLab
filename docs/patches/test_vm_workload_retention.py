import asyncio
import copy

import pytest

from harness.project_analysis import validate_workloads
from harness.tools import Registry


def manifest():
    return validate_workloads({"schema_version": 1, "workloads": [{
        "id": "large", "module": "demo", "function": "process", "role": "primary",
        "args": [[[i / 7, i / 11] for i in range(250)]], "kwargs": {},
    }]})


def submit(pinned, **fields):
    registry = Registry(None, None, None, planner=True,
        planner_workloads=pinned, planner_allow_workload_revision=True)
    plan = {"summary": "Retain measured workloads.", "opportunities": [],
            "stop_reason": "Selection is tested separately.", **fields}
    return asyncio.run(registry.execute("submit_plan", plan))


def test_revision_can_omit_large_pinned_inputs_without_reserializing_them():
    pinned = manifest()
    result = submit(pinned)
    assert result["workloads"] == pinned["workloads"]
    result["workloads"][0]["args"][0][0][0] = 123
    assert pinned["workloads"][0]["args"][0][0][0] == 0


def test_revision_still_rejects_changed_pinned_inputs():
    pinned = manifest()
    revised = copy.deepcopy(pinned["workloads"])
    revised[0]["args"][0][100][0] += .001
    with pytest.raises(ValueError, match="changed pinned inputs or roles"):
        submit(pinned, workloads=revised)


def test_revision_still_rejects_removed_workloads():
    with pytest.raises(ValueError):
        submit(manifest(), workloads=[])


def test_revision_can_add_a_case_without_changing_measured_inputs():
    pinned = manifest()
    revised = copy.deepcopy(pinned["workloads"])
    added = copy.deepcopy(revised[0])
    added.update(id="boundary", args=[[]], role="regression", case="boundary")
    revised.append(added)
    result = submit(pinned, workloads=revised)
    assert result["workloads"][0] == pinned["workloads"][0]
    assert [item["id"] for item in result["workloads"]] == ["large", "boundary"]


