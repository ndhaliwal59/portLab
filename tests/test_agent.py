import asyncio
import copy
import json
import pytest
from harness.agent import run_agent
from harness.budget import Budget, cost, tokens
from harness.config import load_config
from harness.llm import FakeClient, NonRetryableAPIError, RetryableAPIError, UncertainAPIError, fake_response, request_with_retry
from harness.sandbox import Jail
from harness.store import Store
from harness.tools import Registry

DONE = {"status": "done", "files_changed": ["output.rs"], "deviations": [], "blockers": [], "notes": "finished"}


class FakeChecks:
    def run(self, command_id, selector=None):
        if command_id != "check":
            raise ValueError("not allowed")
        return {"returncode": 1, "output": "compiler error"}


class FakeGit:
    def checkpoint(self, path, message):
        return {"sha": "abc", "path": path}


@pytest.fixture
def context(tmp_path):
    (tmp_path / "output.rs").write_text("before")
    store = Store(tmp_path / "runs")
    store.create("test", {"module": "fixture"})
    config = load_config()
    registry = Registry(Jail(tmp_path, ["output.rs"], ["output.rs"]), FakeChecks(), FakeGit())
    yield tmp_path, store, config, registry
    store.close()


def run(context, responses, limits=None, session="writer"):
    root, store, config, registry = context
    if limits:
        config["limits"].update(limits)
    client = FakeClient(responses)
    outcome = asyncio.run(run_agent(client, registry, store, "test", session, [], "port", "claude-sonnet-5-5", config,
                                     Budget.restore(config["limits"], store.events("test"))))
    return outcome, client


def test_multiple_tools_write_commit_and_submit(context):
    outcome, client = run(context, [fake_response(("a", "write_file", {"path": "output.rs", "content": "after"}),
                                                  ("b", "commit_file", {"path": "output.rs", "message": "checkpoint"})),
                                    fake_response(("c", "submit_result", DONE))])
    assert outcome.status == "submitted" and outcome.result == DONE
    assert (context[0] / "output.rs").read_text() == "after"
    assert len(client.requests[1]["messages"][-1]["content"]) == 2


def test_api_failure_retains_status_without_provider_response(context):
    outcome, _ = run(context, [NonRetryableAPIError(400)])
    assert outcome.status == "api_error"
    assert outcome.reason == "NonRetryableAPIError (HTTP 400)"
    errors = context[1].events("test", "api_error")
    assert errors[-1]["payload"] == {"session": "writer", "type": "NonRetryableAPIError", "status": 400}


@pytest.mark.parametrize("tool,arguments", [
    ("read_file", {"path": "../private"}), ("read_file", {"path": "/etc/passwd"}),
    ("write_file", {"path": "other.rs", "content": "x"}),
    ("write_file", {"path": "output.rs", "content": 4}),
    ("run_cmd", {"command_id": "git push"}), ("run_cmd", {"command_id": "check", "shell": "sh"}),
    ("unknown", {}), ("submit_result", {"status": "done"}), ("write_file", []),
    ("submit_result", {**DONE, "files_changed": ["../../outside"]}),
    ("submit_result", {**DONE, "blockers": [{"needs": "x", "reason": "y"}]}),
])
def test_tool_errors_are_returned_and_recovered(context, tool, arguments):
    outcome, client = run(context, [fake_response(("bad", tool, arguments)), fake_response(("ok", "submit_result", DONE))])
    assert outcome.status == "submitted"
    receipt = client.requests[1]["messages"][-1]["content"][0]
    assert receipt["is_error"]


@pytest.mark.parametrize("limits", [{"max_turns": 1}, {"max_tokens": 1}, {"max_cost_usd": 0.000001}])
def test_budget_cutoffs(context, limits):
    outcome, client = run(context, [fake_response(text="continue"), fake_response(("s", "submit_result", DONE))], limits)
    assert outcome.status == "budget_exhausted"
    assert len(client.requests) <= 1


def test_token_budget_is_unbounded_when_limit_is_omitted():
    budget = Budget({"max_turns": 2, "max_cost_usd": 3.0})
    reservation = budget.reserve({"max_tokens": 8192, "system": "x" * 220_000},
                                 {"input": 0.3, "output": 1.2,
                                  "cache_write": 0.3, "cache_read": 0.006})

    assert reservation["tokens"] > 200_000
    assert budget.used_tokens == reservation["tokens"]


def test_turn_budget_is_unbounded_when_limit_is_omitted():
    budget = Budget({"max_tokens": 1_000_000, "max_cost_usd": 3.0})
    pricing = {"input": 0.3, "output": 1.2, "cache_write": 0.3, "cache_read": 0.006}
    for _ in range(45):
        budget.reserve({"max_tokens": 1, "system": "x"}, pricing)

    assert budget.turns == 45


def test_cost_budget_is_unbounded_when_limit_is_omitted():
    budget = Budget({})
    payload = {"max_tokens": 8192, "system": "x" * 2_000_000}
    pricing = {"input": 0.3, "output": 1.2,
               "cache_write": 0.3, "cache_read": 0.006}
    for _ in range(6):
        budget.reserve(payload, pricing)

    assert budget.turns == 6
    assert budget.used_cost > 3.0


def test_compiler_failure_is_a_tool_result(context):
    outcome, client = run(context, [fake_response(("c", "run_cmd", {"command_id": "check"})), fake_response(("s", "submit_result", DONE))])
    assert outcome.status == "submitted"
    receipt = client.requests[1]["messages"][-1]["content"][0]
    assert json.loads(receipt["content"])["returncode"] == 1


def test_completed_session_does_not_call_api_again(context):
    run(context, [fake_response(("s", "submit_result", DONE))])
    outcome, client = run(context, [])
    assert outcome.status == "submitted" and not client.requests


def test_cached_write_receipt_is_not_replayed(context):
    root, store, _, _ = context
    store.event("test", "message", {"session": "writer", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "a", "name": "write_file", "input": {"path": "output.rs", "content": "after"}}]}})
    store.begin_call("test", "writer", "a", "write_file", {"path": "output.rs", "content": "after"})
    store.finish_call("test", "writer", "a", {"is_error": False, "value": {"path": "output.rs"}})
    outcome, _ = run(context, [fake_response(("s", "submit_result", DONE))])
    assert outcome.status == "submitted" and (root / "output.rs").read_text() == "before"


def test_uncertain_pending_mutation_is_not_repeated(context):
    _, store, _, _ = context
    store.event("test", "message", {"session": "writer", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "a", "name": "commit_file", "input": {"path": "output.rs", "message": "x"}}]}})
    store.begin_call("test", "writer", "a", "commit_file", {"path": "output.rs", "message": "x"})
    outcome, client = run(context, [])
    assert outcome.status == "interrupted" and not client.requests


def test_reviewer_cannot_write_or_commit(context):
    context[3].reviewer = True
    context[3].names = ["read_file", "run_cmd", "submit_review"]
    approve = {"verdict": "approve", "issues": []}
    outcome, client = run(context, [fake_response(("w", "write_file", {"path": "output.rs", "content": "bad"})),
                                    fake_response(("r", "submit_review", approve))], session="reviewer")
    assert outcome.result == approve
    assert client.requests[1]["messages"][-1]["content"][0]["is_error"]


@pytest.mark.parametrize("status", [429, 500, 529])
def test_retry_policy(status):
    waits = []
    async def sleep(seconds):
        waits.append(seconds)
    client = FakeClient([RetryableAPIError(status), fake_response(text="ok")])
    response = asyncio.run(request_with_retry(client, {}, sleep=sleep, jitter=lambda: 0))
    assert response["content"][0]["text"] == "ok" and waits == [1]


def test_retry_is_bounded_and_uncertain_connections_are_not_retried():
    async def sleep(_):
        pass
    client = FakeClient([RetryableAPIError(429)] * 3)
    with pytest.raises(RetryableAPIError):
        asyncio.run(request_with_retry(client, {}, attempts=3, sleep=sleep))
    assert len(client.requests) == 3
    client = FakeClient([UncertainAPIError("unknown")])
    with pytest.raises(UncertainAPIError):
        asyncio.run(request_with_retry(client, {}))
    assert len(client.requests) == 1


def test_cached_usage_cost_accounting(context):
    usage = {"input_tokens": 100, "output_tokens": 50, "cache_creation_input_tokens": 200, "cache_read_input_tokens": 1000}
    pricing = context[2]["pricing"]["claude-sonnet-5-5"]
    assert tokens(usage) == 1350
    assert cost(usage, pricing) == pytest.approx(0.0013)
    outcome, _ = run(context, [fake_response(("s", "submit_result", DONE), usage=usage)])
    restored = Budget.restore(context[2]["limits"], context[1].events("test"))
    assert restored.used_tokens == 1350 and restored.used_cost == pytest.approx(0.0013)


def test_store_redacts_and_repairs_jsonl(context, monkeypatch):
    root, store, _, _ = context
    monkeypatch.setenv("DEEPSEEK_API_KEY", "secret-test-key")
    store.event("test", "note", {"text": "secret-test-key"})
    log = root / "runs/test/transcript.jsonl"
    log.write_text("corrupt\n")
    store.repair_transcript("test")
    assert "secret-test-key" not in log.read_text()
    assert "[REDACTED]" in log.read_text()


def test_benchmark_is_a_fixed_controller_template(context):
    class Benchmark:
        def run(self):
            return {"passed": True, "fresh_release_build": True}
    registry = context[3]
    registry.benchmarker = Benchmark()
    assert asyncio.run(registry.execute("run_cmd", {"command_id": "benchmark"}))["fresh_release_build"]
    with pytest.raises(ValueError):
        asyncio.run(registry.execute("run_cmd", {"command_id": "benchmark", "selector": "arbitrary"}))


def test_truncated_response_pauses_without_executing_tools_and_resumes(context):
    truncated = fake_response(("w", "write_file", {"path": "output.rs", "content": "partial"}))
    truncated["stop_reason"] = "max_tokens"
    outcome, client = run(context, [truncated])
    assert outcome.status == "output_limit"
    assert (context[0] / "output.rs").read_text() == "before"
    assert client.requests[0]["thinking"] == {"type": "disabled"}
    assert not context[1].events("test", "agent_end")
    resumed, client = run(context, [fake_response(("s", "submit_result", DONE))])
    assert resumed.status == "submitted" and len(client.requests) == 1


def test_explicit_abandonment_preserves_uncertain_bill_and_session(context):
    root, store, config, registry = context
    store.event("test", "reservation", {"session": "writer", "id": "uncertain", "tokens": 100, "cost": .1})
    outcome, client = run(context, [])
    assert outcome.status == "interrupted" and not client.requests
    store.abandon_request("test", "uncertain", "controller canceled an API-only request; no tool mutation was pending")
    outcome, _ = run(context, [fake_response(("s", "submit_result", DONE))])
    assert outcome.status == "submitted"
    budget = Budget.restore(config["limits"], store.events("test"))
    assert budget.used_cost >= .1


def test_request_recovery_refuses_pending_mutation(context):
    store = context[1]
    store.event("test", "reservation", {"session": "writer", "id": "uncertain", "tokens": 100, "cost": .1})
    store.begin_call("test", "writer", "tool", "write_file", {"path": "output.rs", "content": "x"})
    with pytest.raises(RuntimeError, match="pending tool"):
        store.abandon_request("test", "uncertain", "recovery")


def test_request_recovery_refuses_settled_reservation(context):
    store = context[1]
    store.event("test", "reservation", {"session": "writer", "id": "known", "tokens": 100, "cost": .1})
    store.event("test", "usage", {"session": "writer", "reservation": "known", "tokens": 10, "cost": .01})
    with pytest.raises(ValueError, match="settled"):
        store.abandon_request("test", "known", "recovery")


def test_increased_budget_resumes_same_conversation_without_new_session(context):
    outcome, _ = run(context, [fake_response(text="continue")], {"max_turns": 1})
    assert outcome.status == "budget_exhausted"
    assert not context[1].events("test", "agent_end")
    resumed, client = run(context, [fake_response(("s", "submit_result", DONE))], {"max_turns": 5})
    assert resumed.status == "submitted" and len(client.requests) == 1
    assert len(client.requests[0]["messages"]) > 1
