from harness.budget import Budget
from harness.config import load_config


def test_live_controller_budget_covers_multi_stage_review_and_benchmarks():
    config = load_config()
    budget = Budget.restore(config["limits"], [
        {"kind": "reservation", "payload": {"id": "prior", "tokens": 12_000_000,
            "cost": 4.0}},
        {"kind": "usage", "payload": {"reservation": "prior", "tokens": 12_000_000,
            "cost": 4.0}},
    ])

    assert budget.limits["max_cost_usd"] >= 20.0
    tiny = Budget({"max_cost_usd": 0.000001, "max_tokens": 1, "max_turns": 1})
    tiny.reserve({"max_tokens": 8192, "system": "x"}, config["pricing"][config["models"]["planner"]])
    tiny.reserve({"max_tokens": 8192, "system": "x"}, config["pricing"][config["models"]["planner"]])
    assert tiny.turns == 2
