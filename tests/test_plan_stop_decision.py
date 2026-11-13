"""A planner cannot convert an actionable controller profile into success."""
import pytest

from harness.project_workflow import _validate_plan_workload_estimates


def test_empty_plan_rejects_actionable_profile():
    profile = {
        "workload_decision_state": "actionable-opportunity",
        "workload_opportunities": [{"workload_estimates": [
            {"workload_id": "large", "role": "primary", "reliable": True,
             "conservative_return_bound": .107},
        ]}],
    }
    plan = {"opportunities": [], "stop_reason": "The selected target was below threshold."}
    with pytest.raises(ValueError, match="contradicts the controller's workload opportunity inventory"):
        _validate_plan_workload_estimates(plan, profile)


def test_empty_plan_accepts_verified_below_threshold_profile():
    profile = {
        "workload_decision_state": "no-worthwhile-opportunity",
        "workload_opportunities": [{"workload_estimates": [
            {"workload_id": "large", "role": "primary", "reliable": True,
             "conservative_return_bound": .004},
        ]}],
    }
    plan = {"opportunities": [], "stop_reason": "All measured primary bounds are below threshold."}
    assert _validate_plan_workload_estimates(plan, profile) == plan


def test_empty_plan_cannot_stop_with_insufficient_evidence():
    with pytest.raises(ValueError, match="insufficient"):
        _validate_plan_workload_estimates(
            {"opportunities": [], "stop_reason": "No evidence."},
            {"workload_decision_state": "insufficient-evidence"},
        )
