import asyncio
import copy
import json
import pytest
from harness.agent import run_agent
from harness.budget import Budget, cost, tokens
from harness.config import load_config
from harness.git import Git
from harness.llm import FakeClient, NonRetryableAPIError, RetryableAPIError, UncertainAPIError, fake_response, request_with_retry
from harness.sandbox import Jail
from harness.store import Store
from harness.tools import Registry, SCHEMAS
from jsonschema import Draft202012Validator

DONE = {"status": "done", "files_changed": ["output.rs"], "deviations": [], "blockers": [], "notes": "finished",
        "implemented_member_ids": ["member"], "native_entry_points": ["portlab_native.compute"],
        "native_calls_per_public_call": {"workload": 1}}


def test_submit_result_skip_requires_a_specific_reason():
    schema = SCHEMAS["submit_result"][1]
    skip = {**DONE, "status": "skip", "files_changed": [], "implemented_member_ids": [],
            "native_entry_points": [], "native_calls_per_public_call": {}}
    validator = Draft202012Validator(schema)
    assert validator.is_valid({**skip, "skip_reason": "No work can be removed."})
    assert not validator.is_valid(skip)
    assert not validator.is_valid({**skip, "skip_reason": ""})


class FakeChecks:
    def run(self, command_id, selector=None):
        if command_id != "check":
            raise ValueError("not allowed")
        return {"returncode": 1, "output": "compiler error"}


class FakeGit:
    def checkpoint(self, path, message):
        return {"sha": "abc", "path": path}

    def pending_changes(self):
        return []


@pytest.fixture
def context(tmp_path):
    (tmp_path / "output.rs").write_text("before")
    store = Store(tmp_path / "runs")
    store.create("test", {"module": "fixture"})
    config = load_config()
    registry = Registry(Jail(tmp_path, ["output.rs"], ["output.rs"]), FakeChecks(), FakeGit())
    yield tmp_path, store, config, registry
    store.close()


def run(context, responses, limits=None, session="writer", max_turns=60):
    root, store, config, registry = context
    if limits:
        config["limits"].update(limits)
    client = FakeClient(responses)
    outcome = asyncio.run(run_agent(client, registry, store, "test", session, [], "port", "claude-sonnet-5-5", config,
                                     Budget.restore(config["limits"], store.events("test")), max_turns=max_turns))
    return outcome, client


@pytest.fixture
def checkpoint_context(context):
    root, _, _, registry = context
    git = Git(root)
    git._run("init", "--initial-branch=port/test")
    (root / ".gitignore").write_text("runs/\n")
    git.checkpoint(".gitignore", "Ignore controller evidence")
    git.checkpoint("output.rs", "Record initial output")
    registry.git = git
    return context


def test_done_rejects_edits_after_checkpoint_and_worker_can_repair(checkpoint_context):
    outcome, client = run(checkpoint_context, [
        fake_response(
            ("write-first", "write_file", {"path": "output.rs", "content": "first"}),
            ("checkpoint-first", "commit_file", {"path": "output.rs", "message": "First checkpoint"}),
            ("write-final", "write_file", {"path": "output.rs", "content": "final"}),
            ("premature-done", "submit_result", {**DONE, "files_changed": []})),
        fake_response(
            ("checkpoint-final", "commit_file", {"path": "output.rs", "message": "Final checkpoint"}),
            ("done", "submit_result", DONE)),
    ])
    assert outcome.status == "submitted"
    assert len(client.requests) == 2
    receipt = client.requests[1]["messages"][-1]["content"][-1]
    assert receipt["is_error"]
    detail = json.loads(receipt["content"])["detail"]
    assert "output.rs" in detail and "commit_file" in detail
    git = checkpoint_context[3].git
    assert git.clean()
    assert git._run("show", "HEAD:output.rs") == "final"
    assert "First checkpoint" in git._run("log", "--format=%s")
    endings = checkpoint_context[1].events("test", "agent_end")
    assert len(endings) == 1 and endings[0]["payload"]["outcome"]["status"] == "submitted"


@pytest.mark.parametrize("status", ["blocked", "failed"])
def test_unsuccessful_submission_preserves_uncheckpointed_work(checkpoint_context, status):
    outcome, _ = run(checkpoint_context, [fake_response(
        ("write", "write_file", {"path": "output.rs", "content": "incomplete"}),
        ("done", "submit_result", {**DONE, "status": status})),
    ])
    assert outcome.status == "submitted" and outcome.result["status"] == status
    assert (checkpoint_context[0] / "output.rs").read_text() == "incomplete"
    assert not checkpoint_context[3].git.clean()


def test_terminal_submission_before_a_mutation_must_be_retried(checkpoint_context):
    outcome, client = run(checkpoint_context, [
        fake_response(
            ("premature-done", "submit_result", DONE),
            ("write", "write_file", {"path": "output.rs", "content": "final"})),
        fake_response(
            ("checkpoint", "commit_file", {"path": "output.rs", "message": "Final checkpoint"}),
            ("done", "submit_result", DONE)),
    ])
    assert outcome.status == "submitted" and len(client.requests) == 2
    receipt = client.requests[1]["messages"][-1]["content"][0]
    assert receipt["is_error"]
    assert "final tool call" in json.loads(receipt["content"])["detail"]
    assert checkpoint_context[3].git.clean()
    assert checkpoint_context[3].git._run("show", "HEAD:output.rs") == "final"


def test_multiple_tools_write_commit_and_submit(context):
    outcome, client = run(context, [fake_response(("a", "write_file", {"path": "output.rs", "content": "after"}),
                                                  ("b", "commit_file", {"path": "output.rs", "message": "checkpoint"})),
                                    fake_response(("c", "submit_result", DONE))])
    assert outcome.status == "submitted" and outcome.result == DONE
    assert (context[0] / "output.rs").read_text() == "after"
    assert len(client.requests[1]["messages"][-1]["content"]) == 2
    assert len(context[1].events("test", "api_timing")) == 2
    assert sum(event["payload"]["request_bytes"] > 0
               for event in context[1].events("test", "api_timing")) == 2
    assert len(context[1].events("test", "tool_timing")) == 3


def test_run_cmd_accepts_multi_file_selectors_and_rejects_conflicts(tmp_path):
    class CaptureChecks:
        mapped_tests = {"candidate/tests/a.py", "candidate/tests/b.py"}

        def run(self, **arguments):
            return arguments

    registry = Registry(Jail(tmp_path, [], []), CaptureChecks(), FakeGit(),
                        allowed_commands={"mapped_tests"})
    result = asyncio.run(registry.execute("run_cmd", {"command_id": "mapped_tests",
        "selectors": ["candidate/tests/a.py", "candidate/tests/b.py"]}))
    assert result == {"command_id": "mapped_tests",
        "selectors": ["candidate/tests/a.py", "candidate/tests/b.py"]}
    schema = next(item["input_schema"]["properties"] for item in registry.definitions()
                  if item["name"] == "run_cmd")
    assert schema["selector"]["enum"] == sorted(CaptureChecks.mapped_tests)
    assert schema["selectors"]["items"]["enum"] == sorted(CaptureChecks.mapped_tests)
    with pytest.raises(ValueError, match="not both"):
        asyncio.run(registry.execute("run_cmd", {"command_id": "mapped_tests",
            "selector": "candidate/tests/a.py", "selectors": ["candidate/tests/b.py"]}))
    with pytest.raises(Exception):
        asyncio.run(registry.execute("run_cmd", {"command_id": "mapped_tests", "selectors": []}))


def test_api_failure_retains_status_without_provider_response(context):
    outcome, _ = run(context, [NonRetryableAPIError(400)])
    assert outcome.status == "api_error"
    assert outcome.reason == "NonRetryableAPIError (HTTP 400)"
    errors = context[1].events("test", "api_error")
    assert errors[-1]["payload"] == {"session": "writer", "type": "NonRetryableAPIError", "status": 400}


def test_thinking_reviewer_can_use_the_configured_response_limit(context):
    context[2].setdefault("api", {})["thinking"] = "enabled"
    outcome, client = run(context, [fake_response(("done", "submit_result", DONE))],
                          session="implementation-review")
    assert outcome.status == "submitted"
    assert client.requests[0]["max_tokens"] == context[2]["limits"]["max_output_tokens"]
    assert client.requests[0]["thinking"] == {"type": "enabled"}


def test_writer_must_save_measured_boundary_before_editing(context):
    registry = context[3]
    registry.require_progress = True
    progress = {"decisions": ["use complete Rust operation"], "completed_work": [],
        "next_actions": ["implement"], "blockers": [],
        "rationale": "decode the frame in one native entry",
        "expected_effect": "fewer Python crossings",
        "uncertainty": "callback frequency is unknown",
        "proposed_native_boundary": "decode full frame", "native_representation": "Rust owned",
        "measured_entry_points": ["demo.decode"], "connected_helpers": ["parse_table"],
        "boundary_member_ids": ["member"], "expected_crossing_counts": {"workload": 1},
        "call_counts": {"workload": 1}, "argument_shapes": "bytes input",
        "crossing_costs": "one entry crossing; conversion and retained Python are priced; no callback"}
    outcome, client = run(context, [
        fake_response(("early", "write_file", {"path": "output.rs", "content": "candidate"})),
        fake_response(("progress", "save_progress", progress)),
        fake_response(("write", "write_file", {"path": "output.rs", "content": "candidate"}),
            ("checkpoint", "commit_file", {"path": "output.rs", "message": "candidate"}),
            ("done", "submit_result", DONE)),
    ])
    assert outcome.status == "submitted"
    results = context[1].events("test", "tool_result")
    assert any(row["payload"].get("name") == "write_file" and
               row["payload"]["receipt"]["is_error"] for row in results)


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
    assert outcome.status == "submitted"
    assert len(client.requests) == 2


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


def test_three_equivalent_command_failures_on_unchanged_source_end_session(context):
    responses = [fake_response((f"c{i}", "run_cmd", {"command_id": "check"}))
                 for i in range(3)]
    outcome, client = run(context, responses)
    assert outcome.status == "failed"
    assert "equivalent tool failures" in outcome.reason
    assert len(client.requests) == 3


def test_completed_exchange_context_compacts_and_keeps_full_transcript(context):
    root, store, config, _registry = context
    config["limits"]["context_compaction_bytes"] = 40_000
    (root / "output.rs").write_text("x" * 5000)
    outcome, client = run(context, [
        *[fake_response((f"r{i}", "read_file", {"path": "output.rs"})) for i in range(6)],
        fake_response(("s", "submit_result", DONE))])
    assert outcome.status == "submitted"
    assert store.events("test", "context_checkpoint")
    assert len(store.events("test", "message")) >= 5
    assert len(json.dumps(client.requests[-1]["messages"])) < len(
        json.dumps([event["payload"]["message"] for event in store.events("test", "message")]))
    assert all(len(json.dumps(request, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
               <= int(config["limits"]["context_compaction_bytes"] * .75)
               for request in client.requests)


def test_large_prompt_artifact_is_readable_inside_the_worker_jail(context):
    root, _, _, registry = context
    prompt = "full requirements " + ("x" * (48 * 1024))
    client = FakeClient([
        fake_response(("read-prompt", "read_file", {
            "path": "runs/bundle/session-prompt-writer.md", "max_lines": 2})),
        fake_response(("done", "submit_result", DONE)),
    ])
    outcome = asyncio.run(run_agent(client=client, registry=registry, store=context[1],
        run_id="test", session="large-prompt", system=[], prompt=prompt,
        model="claude-sonnet-5-5", config=context[2],
        budget=Budget.restore(context[2]["limits"], context[1].events("test"))))
    assert outcome.status == "submitted"
    artifact = root / "runs/bundle/session-prompt-large-prompt.md"
    assert artifact.read_text() == prompt
    assert artifact.resolve() in registry.jail.readable
    requests = client.requests
    assert "sha256" in requests[0]["messages"][0]["content"]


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


def test_review_reserves_a_decision_window_without_automatic_approval(context):
    root, store, _, registry = context
    (root / "output.rs").write_text("first\nsecond\n")
    registry.reviewer = True
    registry.names = ["read_file", "submit_review"]
    verdict = {"verdict": "inconclusive", "reason": "Missing a required protocol witness", "issues": []}
    outcome, client = run(context, [
        fake_response(("one", "read_file", {"path": "output.rs", "start_line": 1, "max_lines": 1})),
        fake_response(("two", "read_file", {"path": "output.rs", "start_line": 2, "max_lines": 1})),
        fake_response(("late-read", "read_file", {"path": "output.rs"})),
        fake_response(("verdict", "submit_review", verdict)),
    ], session="reviewer", max_turns=8)
    assert outcome.status == "submitted" and outcome.result == verdict
    assert [tool["name"] for tool in client.requests[2]["tools"]] == ["submit_review"]
    assert "do not approve solely to finish" in client.requests[2]["messages"][-1]["content"]
    assert client.requests[3]["messages"][-1]["content"][0]["is_error"]
    assert len(store.events("test", "review_decision_requested")) == 1


def test_review_compaction_preserves_witness_conclusions_and_read_coverage(context):
    root, store, _, registry = context
    (root / "output.rs").write_text("a" * 2400 + "\n" + "b" * 2400 + "\n" + "c" * 2400)
    registry.reviewer = True
    registry.names = ["read_file", "run_review_witness", "submit_review"]
    registry.witness_runner = lambda _source: {"receipt_id": "receipt-important", "witness_hash": "source",
        "outcomes": {"reference": "x" * 3000, "candidate": "y" * 3000},
        "stable": True, "inconclusive": False, "reproducible_difference": True}
    verdict = {"verdict": "inconclusive", "reason": "Evidence needs independent confirmation", "issues": []}
    outcome, _ = run(context, [
        fake_response(("probe", "run_review_witness", {"source": "def probe(package): return 1"})),
        *[fake_response((f"page-{i}", "read_file", {"path": "output.rs", "start_line": i + 1,
                                                    "max_lines": 1})) for i in range(3)],
        fake_response(("verdict", "submit_review", verdict)),
    ], limits={"context_compaction_bytes": 16000}, session="reviewer")
    assert outcome.status == "submitted"
    summaries = [event["payload"]["summary"] for event in store.events("test", "context_checkpoint")]
    assert any('"reproducible_differences":1' in summary and "receipt-important" in summary
               and "output.rs" in summary for summary in summaries)


def test_review_requires_witness_before_inspection_churn_even_after_compaction_and_resume(context):
    root, store, _, registry = context
    (root / 'output.rs').write_text('\n'.join(str(i) + 'x' * 2400 for i in range(18)))
    registry.reviewer = True
    registry.names = ['read_file', 'run_review_witness', 'submit_review']
    registry.witness_runner = lambda _source: {'receipt_id': 'valid-probe', 'witness_hash': 'new-source',
        'stable': True, 'inconclusive': False, 'reproducible_difference': False}
    outcome, _ = run(context, [*[fake_response((f'read-{i}', 'read_file',
        {'path': 'output.rs', 'start_line': i + 1, 'max_lines': 1})) for i in range(16)],
        UncertainAPIError('timeout')], limits={'context_compaction_bytes': 40000}, session='reviewer')
    assert outcome.status == 'api_pause'
    assert store.events('test', 'context_checkpoint')
    from harness.project_writer import _abandon_unanswered_api_pause
    _abandon_unanswered_api_pause(store, 'test', 'reviewer')
    verdict = {'verdict': 'inconclusive', 'reason': 'Other boundaries remain unverified', 'issues': []}
    outcome, client = run(context, [
        fake_response(('blocked-read', 'read_file', {'path': 'output.rs', 'start_line': 17, 'max_lines': 1})),
        fake_response(('probe', 'run_review_witness', {'source': 'def probe(package): return package.parse(1)'})),
        fake_response(('resumed-read', 'read_file', {'path': 'output.rs', 'start_line': 17, 'max_lines': 1})),
        fake_response(('verdict', 'submit_review', verdict))], session='reviewer')
    assert outcome.status == 'submitted' and outcome.result == verdict, outcome
    assert 'read_file' not in [tool['name'] for tool in client.requests[0]['tools']]
    assert 'read_file' in [tool['name'] for tool in client.requests[2]['tools']]
    blocked = [e for e in store.session_events('test', 'reviewer')
               if e['kind'] == 'tool_result' and e['payload']['id'] == 'blocked-read'][0]
    assert blocked['payload']['receipt']['is_error']


def test_invalid_inconclusive_and_repeated_witnesses_do_not_renew_review_reads():
    from harness.agent import _ReviewCadence
    cadence = _ReviewCadence()
    valid = {'receipt_id': 'receipt', 'witness_hash': 'hash', 'stable': True, 'inconclusive': False}
    cadence.observe('first-probe', 'run_review_witness', {'value': valid})
    for i in range(16):
        cadence.observe(str(i), 'read_file', {'value': {'content': str(i)}})
    assert cadence.needs_witness
    cadence.observe('repeat', 'run_review_witness', {'value': valid})
    cadence.observe('uncertain', 'run_review_witness', {'value': {**valid, 'witness_hash': 'other', 'inconclusive': True}})
    cadence.observe('invalid', 'run_review_witness', {'value': {**valid, 'witness_hash': 'invalid', 'outcomes': {
        'reference': [{'reason': 'invalid-witness'}], 'candidate': [{'reason': 'invalid-witness'}]}}})
    assert cadence.needs_witness
    cadence.observe('second-probe', 'run_review_witness', {'value': {**valid, 'witness_hash': 'second'}})
    assert not cadence.needs_witness and cadence.reads == 0


def test_review_ledger_does_not_count_legacy_rejected_syntax_as_equivalence():
    from harness.agent import _review_recovery_summary
    invalid = {"status": "exception", "exception": "builtins.ValueError",
               "message": "witness syntax is not allowed: LShift"}
    text = _review_recovery_summary([{"kind": "tool_result", "payload": {
        "name": "run_review_witness", "receipt": {"is_error": False, "value": {
            "receipt_id": "legacy", "stable": True, "inconclusive": False,
            "reproducible_difference": False, "outcomes": {"reference": [invalid], "candidate": [invalid]}}}}}])
    ledger = json.loads(text.split(": ", 1)[1])
    assert ledger["matching_valid_witnesses"] == 0
    assert ledger["invalid_witness_calls"] == 1
    assert ledger["witness_receipts"][0]["inconclusive"]


@pytest.mark.parametrize("reviewer", [False, True])
def test_agent_can_inspect_more_than_twelve_distinct_pages(context, reviewer):
    root, _, _, registry = context
    pages = root / "review-pages.txt"
    pages.write_text("".join(f"page {index}\n" for index in range(20)))
    registry.jail.readable.append(pages.resolve())
    registry.reviewer = reviewer
    if reviewer:
        registry.names = ["read_file", "submit_review"]
    responses = [fake_response((f"read-{index}", "read_file", {
        "path": "review-pages.txt", "start_line": index + 1, "max_lines": 1}))
        for index in range(13)]
    result = {"verdict": "approve", "issues": []} if reviewer else DONE
    terminal = "submit_review" if reviewer else "submit_result"
    responses.append(fake_response(("review", terminal, result)))

    outcome, client = run(context, responses, session="reviewer")

    assert outcome.status == "submitted" and outcome.result == result
    assert len(client.requests) == 14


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


def test_uncertain_connection_pauses_without_ending_the_session(context):
    outcome, _ = run(context, [UncertainAPIError("timeout")])
    assert outcome.status == "api_pause"
    assert not context[1].events("test", "agent_end")
    reservation = context[1].events("test", "reservation")[-1]["payload"]["id"]
    context[1].abandon_request("test", reservation, "client timeout before a response body")
    resumed, _ = run(context, [fake_response(("s", "submit_result", DONE))])
    assert resumed.status == "submitted"


def test_truncated_response_pauses_without_executing_tools_and_resumes(context):
    context[2].setdefault("api", {})["thinking"] = "disabled"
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


def test_turn_limit_does_not_pause_the_session(context):
    outcome, client = run(context, [fake_response(text="continue"),
                                    fake_response(("s", "submit_result", DONE))], {"max_turns": 1})
    assert outcome.status == "submitted"
    assert len(client.requests) == 2


def test_lone_surrogate_in_prior_response_is_escaped_before_next_api_call(context):
    outcome, client = run(context, [fake_response(text="lone surrogate: \ud800"),
                                    fake_response(("s", "submit_result", DONE))])

    assert outcome.status == "submitted"
    assert len(client.requests) == 2
    sent = json.dumps(client.requests[1], ensure_ascii=True)
    assert "\\ud800" in sent
    assert all(not 0xD800 <= ord(char) <= 0xDFFF for char in sent)


def test_read_only_turns_stay_bounded_after_resume(context):
    root, store, config, _ = context
    config["limits"]["context_compaction_bytes"] = 40_000
    (root / "output.rs").write_text("x" * 5000)
    reads = [fake_response((f"read-{index}", "read_file", {"path": "output.rs"}))
             for index in range(14)]
    paused, client = run(context, [*reads[:10], {**fake_response(text="truncated"), "stop_reason": "max_tokens"}])
    assert paused.status == "output_limit"
    assert len(client.requests) == 11
    assert store.events("test", "context_checkpoint")
    outcome, client = run(context, reads[10:])
    assert outcome.status == "failed"
    assert "12 turns" in outcome.reason
    assert len(client.requests) == 2
    turns = [event["payload"]["completed_turn"] for event in store.session_events("test", "writer")
             if event["payload"].get("completed_turn")]
    assert turns[-1]["writer_idle_turns"] == 12


def test_terminal_submission_wins_on_last_writer_turn(context):
    reads = [fake_response((f"read-{i}", "read_file", {"path": "output.rs"})) for i in range(11)]
    outcome, client = run(context, [*reads, fake_response(("done", "submit_result", DONE))])
    assert outcome.status == "submitted"
    assert len(client.requests) == 12


def test_required_plan_on_last_planning_turn_leaves_time_to_edit(context):
    root, store, _, registry = context
    registry.require_progress = True
    plan = {"rationale": "The loop dominates runtime.", "expected_effect": "Remove that loop.",
            "uncertainty": "Behavior still needs verification."}
    invalid = {**plan, "expected_crossings_counts": {"decode": 1}}
    reads = [fake_response((f"read-{i}", "read_file", {"path": "output.rs"})) for i in range(9)]
    outcome, client = run(context, [*reads,
        fake_response(("early-edit", "write_file", {"path": "output.rs", "content": "after"})),
        fake_response(("invalid-plan", "save_progress", invalid)),
        fake_response(("plan", "save_progress", plan)),
        fake_response(("edit", "write_file", {"path": "output.rs", "content": "after"})),
        fake_response(("done", "submit_result", DONE))])
    assert outcome.status == "submitted" and len(client.requests) == 14
    assert (root / "output.rs").read_text() == "after"
    turns = [e["payload"]["completed_turn"] for e in store.events("test", "message")
             if e["payload"].get("completed_turn")]
    assert turns[10]["writer_idle_turns"] == 10
    assert turns[11]["writer_idle_turns"] == 11
    assert turns[11]["writer_changed"] is False
    assert turns[12]["writer_changed"] is True


def test_repeated_plans_do_not_extend_edit_allowance_across_resume(context):
    _, store, _, registry = context
    registry.require_progress = True
    plan = {"rationale": "Port the loop.", "expected_effect": "Less Python work.",
            "uncertainty": "Not yet measured."}
    saves = [fake_response((f"plan-{i}", "save_progress", plan)) for i in range(13)]
    paused, _ = run(context, [*saves[:6],
        {**fake_response(text="truncated"), "stop_reason": "max_tokens"}])
    assert paused.status == "output_limit"
    outcome, client = run(context, saves[6:])
    assert outcome.status == "failed" and len(client.requests) == 5
    assert outcome.result["writer_stall"] and not outcome.result["candidate_changed"]
    assert "12 turns" in outcome.reason
    turns = [e["payload"]["completed_turn"] for e in store.events("test", "message")
             if e["payload"].get("completed_turn")]
    assert turns[-1]["writer_idle_turns"] == 12


@pytest.mark.parametrize("first_edit", [
    ("write_file", {"path": "output.rs", "content": "after"}),
    ("patch_file", {"path": "output.rs", "old_text": "before", "new_text": "after"}),
])
def test_new_source_edit_extends_session_but_unchanged_writes_do_not(context, first_edit):
    _, store, _, _ = context
    reads = [fake_response((f"read-{index}", "read_file", {"path": "output.rs"}))
             for index in range(11)]
    unchanged_writes = [fake_response((f"same-{index}", "write_file", {
        "path": "output.rs", "content": "after"})) for index in range(12)]

    outcome, client = run(context, [*reads, fake_response(("edit", *first_edit)), *unchanged_writes])

    assert outcome.status == "failed"
    assert len(client.requests) == 24
    turns = [event["payload"]["completed_turn"] for event in store.session_events("test", "writer")
             if event["payload"].get("completed_turn")]
    assert turns[11]["writer_idle_turns"] == 0
    assert turns[-1]["writer_idle_turns"] == 12


def test_session_stops_after_sixty_turns_with_progress(context):
    responses = [fake_response((f"edit-{index}", "write_file",
                                {"path": "output.rs", "content": str(index)}))
                 for index in range(60)]
    outcome, client = run(context, responses)
    assert outcome.status == "failed"
    assert "60-turn limit" in outcome.reason
    assert len(client.requests) == 60


def test_overlapping_source_pages_do_not_refresh_writer_progress(context):
    root, store, _, _ = context
    (root / "output.rs").write_text("".join(f"line {i}\n" for i in range(20)))
    reads = [fake_response(("full", "read_file", {"path": "output.rs"}))]
    reads += [fake_response((f"overlap-{i}", "read_file", {
        "path": "./output.rs", "start_line": 1 + i % 3, "max_lines": i + 1})) for i in range(12)]
    outcome, client = run(context, reads)
    assert outcome.status == "failed" and len(client.requests) == 13
    turns = [e["payload"]["completed_turn"] for e in store.events("test", "message")
             if e["payload"].get("completed_turn")]
    assert turns[-1]["writer_idle_turns"] == 12
    assert all(not turn["progress"] for turn in turns[1:])


def test_writer_inspection_window_requires_action_then_allows_reads(context):
    root, _, _, registry = context
    (root / "output.rs").write_text("".join(f"line {i}\n" for i in range(30)))
    registry.require_progress = True
    plan = {"rationale": "Port the observed loop", "expected_effect": "Remove Python work",
            "uncertainty": "Needs measurement"}
    responses = [fake_response((f"read-{i}", "read_file", {
        "path": "output.rs", "start_line": i + 1, "max_lines": 1})) for i in range(24)]
    responses += [fake_response(("late", "read_file", {"path": "output.rs"})),
        fake_response(("plan", "save_progress", plan)),
        fake_response(("edit", "write_file", {"path": "output.rs", "content": "candidate"})),
        fake_response(("changed", "read_file", {"path": "output.rs"})),
        fake_response(("done", "submit_result", DONE))]
    outcome, client = run(context, responses)
    assert outcome.status == "submitted"
    assert "read_file" not in [t["name"] for t in client.requests[24]["tools"]]
    assert client.requests[25]["messages"][-1]["content"][0]["is_error"]
    assert "read_file" in [t["name"] for t in client.requests[27]["tools"]]


def test_writer_coverage_and_inspection_allowance_survive_compaction_and_resume(context):
    root, store, _, _ = context
    (root / "output.rs").write_text("".join(f"{i}:" + "x" * 3000 + "\n" for i in range(30)))
    reads = [fake_response((f"read-{i}", "read_file", {
        "path": "output.rs", "start_line": i + 1, "max_lines": 1})) for i in range(23)]
    outcome, _ = run(context, [*reads[:18],
        {**fake_response(text="truncated"), "stop_reason": "max_tokens"}],
        limits={"context_compaction_bytes": 40000})
    assert outcome.status == "output_limit"
    summaries = [e["payload"]["summary"] for e in store.events("test", "context_checkpoint")]
    assert any("Writer inspection ledger" in text and "byte_ranges" in text for text in summaries)
    outcome, client = run(context, [*reads[18:],
        fake_response(("blocked", "read_file", {"path": "output.rs"})),
        fake_response(("edit", "write_file", {"path": "output.rs", "content": "candidate"})),
        fake_response(("new-version", "read_file", {"path": "output.rs"})),
        fake_response(("same-version", "read_file", {"path": "./output.rs", "max_lines": 2})),
        fake_response(("done", "submit_result", DONE))])
    assert outcome.status == "submitted"
    assert "read_file" not in [t["name"] for t in client.requests[5]["tools"]]
    turns = [e["payload"]["completed_turn"] for e in store.events("test", "message")
             if e["payload"].get("completed_turn")]
    assert turns[23]["writer_action_idle_turns"] == 24
    assert turns[-2]["progress"] == []  # Same bytes under another page request.


def test_writer_compaction_preserves_completed_edits_and_smoke_verdict(context):
    root, store, _, registry = context
    registry.checks.run = lambda *_args, **_kwargs: {
        "initial_native_timed_calls": {"large": "x" * 50000}, "passed": True,
        "outputs_equivalent": True, "native_calls_verified": True,
        "candidate_wheel_sha256": "f" * 64, "native_call_diagnostics": []}
    outcome, _ = run(context, [
        fake_response(("edit", "write_file", {"path": "output.rs", "content": "fixed counter"})),
        fake_response(("smoke", "run_cmd", {"command_id": "smoke"})),
        fake_response(("done", "submit_result", DONE)),
    ], limits={"context_compaction_bytes": 40000})
    assert outcome.status == "submitted" and (root / "output.rs").read_text() == "fixed counter"
    summaries = [e['payload']['summary'] for e in store.events('test', 'context_checkpoint')]
    assert any('"passed": true' in s and '"native_calls_verified": true' in s and
               'f' * 64 in s and json.loads(s.split('Writer inspection ledger: ', 1)[1])['changed_paths'] ==
               ['output.rs'] for s in summaries)


def test_writer_validation_summary_retains_performance_failure():
    from harness.agent import _writer_validation_summary
    value = {"passed": False, "large_trace": "x" * 50000, "performance": {
        "pair_runtime_improvement_percent": [85, 86, 87], "case_timings": [
            {"id": "fast", "repeated_regression": False},
            {"id": "ipv4-format", "repeated_regression": True,
             "reference_median_ns": 28000, "candidate_median_ns": 38000}]}}
    summary = _writer_validation_summary(value)
    assert summary["passed"] is False and "large_trace" not in summary
    assert summary["performance"]["pair_runtime_improvement_percent"] == [85, 86, 87]
    assert summary["performance"]["regressed_case_timings"] == value["performance"]["case_timings"][1:]


def test_distinct_validation_commands_count_once_per_input(context):
    _, store, _, registry = context
    class Checks:
        def run(self, **kwargs):
            return {"returncode": 0, "validation_input_sha256": "same-source"}
    registry.checks = Checks()
    registry.allowed_commands = {"check", "smoke"}
    outcome, _ = run(context, [
        fake_response(("check", "run_cmd", {"command_id": "check"})),
        fake_response(("smoke", "run_cmd", {"command_id": "smoke"})),
        *[fake_response((f"repeat-{i}", "run_cmd", {"command_id": "check"})) for i in range(12)]])
    assert outcome.status == "failed"
    turns = [e["payload"]["completed_turn"] for e in store.events("test", "message")
             if e["payload"].get("completed_turn")]
    assert turns[0]["writer_idle_turns"] == turns[1]["writer_idle_turns"] == 0
    assert turns[-1]["writer_idle_turns"] == 12


def test_reverted_candidate_does_not_extend_writer_session(context):
    outcome, client = run(context, [
        *[fake_response((f"edit-{i}", "write_file", {"path": "output.rs", "content": content}))
          for i, content in enumerate(["after", "before", "after"] * 6)],
    ])
    assert outcome.status == "failed"
    assert outcome.result["candidate_changed"] is True
    assert len(client.requests) == 14
