"""Small injectable Messages/tool loop; workflow orchestration lives elsewhere."""
from __future__ import annotations
from dataclasses import dataclass
import json
import time
import uuid
import hashlib
from .budget import BudgetExceeded
from .llm import NonRetryableAPIError, RetryableAPIError, UncertainAPIError, request_with_retry

MAX_SESSION_TURNS = 60
MAX_NO_PROGRESS_TURNS = 12


def _escape_surrogates(value):
    """Represent lone UTF-16 surrogates as JSON escapes before API transport."""
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    if isinstance(value, list):
        return [_escape_surrogates(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_escape_surrogates(item) for item in value)
    if isinstance(value, dict):
        return {_escape_surrogates(key): _escape_surrogates(item) for key, item in value.items()}
    return value


def _writable_fingerprint(registry):
    jail = getattr(registry, "jail", None)
    files = []
    for path in sorted(getattr(jail, "writable", [])):
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            digest = None
        files.append((str(path.relative_to(jail.root)), digest))
    return hashlib.sha256(json.dumps(files).encode()).hexdigest()


@dataclass
class Outcome:
    status: str
    result: dict | None = None
    reason: str = ""


async def run_agent(client, registry, store, run_id, session, system, prompt, model, config, budget,
                    *, max_turns=MAX_SESSION_TURNS):
    own = (store.session_events(run_id, session) if hasattr(store, "session_events") else
           [e for e in store.events(run_id) if e["payload"].get("session") == session])
    witness_receipts = getattr(registry, "witness_receipts", None)
    if isinstance(witness_receipts, dict):
        for event in own:
            payload = event.get("payload", {})
            if event.get("kind") == "tool_result" and payload.get("name") == "run_review_witness":
                receipt = (payload.get("receipt") or {}).get("value", {})
                if isinstance(receipt, dict) and receipt.get("receipt_id"):
                    witness_receipts[receipt["receipt_id"]] = receipt
    if any(event.get("kind") == "tool_result" and
           event.get("payload", {}).get("name") == "save_progress" and
           not (event.get("payload", {}).get("receipt") or {}).get("is_error")
           for event in own):
        registry.progress_saved = True
    completed = [e for e in own if e["kind"] == "agent_end" and
                 e["payload"]["outcome"]["status"] not in {"budget_exhausted", "output_limit"}]
    if completed:
        return Outcome(**completed[-1]["payload"]["outcome"])
    reservations = {e["payload"]["id"] for e in own if e["kind"] == "reservation"}
    settled = {e["payload"]["reservation"] for e in own if e["kind"] == "usage"}
    abandoned = {e["payload"]["reservation"] for e in own if e["kind"] == "abandoned_request"}
    if reservations - settled - abandoned:
        return Outcome("interrupted", reason="unsettled API request; inspect before resuming")
    checkpoints = [e for e in own if e["kind"] == "context_checkpoint" and
                   e["payload"].get("schema_version") == 2]
    if checkpoints:
        checkpoint = checkpoints[-1]
        messages = list(checkpoint["payload"]["messages"])
        messages.extend(e["payload"]["message"] for e in own
                        if e["kind"] == "message" and e["seq"] > checkpoint["seq"])
    else:
        messages = [e["payload"]["message"] for e in own if e["kind"] == "message"]

    prompt_limit = 48 * 1024
    def externalize_prompt(value):
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False, default=str)
        jail = getattr(registry, "jail", None)
        if jail is None:
            raise ValueError("initial prompt exceeds the 48 KiB limit and has no readable artifact location")
        relative = f"runs/bundle/session-prompt-{session}.md"
        destination = jail.root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.is_symlink():
            raise ValueError("session prompt artifact path is unsafe")
        destination.write_text(value, encoding="utf-8")
        # The task tool jail is an explicit file allowlist. Make the newly
        # written prompt artifact readable through read_file before asking the
        # worker to retrieve it; otherwise a compact prompt can only point at
        # an artifact the worker is forbidden to open.
        allowed = destination.resolve()
        if allowed not in jail.readable:
            jail.readable.append(allowed)
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
        return (f"Read the complete task prompt at {relative} (sha256 {digest}) before acting. "
                "It contains the full task requirements and source evidence.")

    def _inline_writer_contract(content):
        text = content if isinstance(content, str) else ""
        return any(token in text for token in (
            '"contract":"portlab-writer-v1"', '"contract": "portlab-writer-v1"',
            '"contract":"portlab-writer-v2"', '"contract": "portlab-writer-v2"',
            '"contract":"portlab-writer-v3"', '"contract": "portlab-writer-v3"'))

    if _inline_writer_contract(prompt):
        if len(prompt.encode("utf-8")) > prompt_limit:
            return Outcome("failed", reason="inline writer contract exceeds the prompt limit")
    elif len(prompt.encode("utf-8")) > prompt_limit:
        try:
            prompt = externalize_prompt(prompt)
        except ValueError as error:
            return Outcome("failed", reason=str(error))

    if messages and messages[0].get("role") == "user":
        first_content = messages[0].get("content", "")
        first_bytes = (first_content.encode("utf-8") if isinstance(first_content, str) else
                       json.dumps(first_content, ensure_ascii=False, default=str).encode("utf-8"))
        if _inline_writer_contract(first_content):
            if len(first_bytes) > prompt_limit:
                return Outcome("failed", reason="inline writer contract exceeds the prompt limit")
        elif len(first_bytes) > prompt_limit:
            try:
                messages[0] = {"role": "user", "content": externalize_prompt(first_content)}
            except ValueError as error:
                return Outcome("failed", reason=str(error))
            store.event(run_id, "context_checkpoint", {"schema_version": 2,
                "session": session, "summary": "", "messages": messages,
                "serialized_bytes": len(json.dumps(messages, separators=(",", ":"),
                    ensure_ascii=False).encode("utf-8"))})

    def append(message, turn=None):
        messages.append(message)
        payload = {"session": session, "message": message}
        if turn is not None:
            payload["completed_turn"] = turn
        store.event(run_id, "message", payload)

    def finish(outcome):
        store.event(run_id, "agent_end", {"session": session, "outcome": outcome.__dict__})
        return outcome

    if not messages:
        append({"role": "user", "content": prompt})
    terminal_name = registry.terminal_name
    # A crash after the terminal tool receipt does not require another API call.
    for event in reversed(own):
        if event["kind"] == "tool_result" and event["payload"].get("name") == terminal_name:
            receipt = event["payload"]["receipt"]
            if not receipt["is_error"]:
                return finish(Outcome("submitted", receipt["value"]))
    retry_state = {}
    turns = idle_turns = 0
    progress_keys = set()
    for event in own:
        if event["kind"] == "tool_retry_state":
            retry_state = event["payload"].get("state", {})
        elif event["kind"] == "message" and (turn := event["payload"].get("completed_turn")):
            turns = turn["turn"]
            idle_turns = turn["idle_turns"]
            progress_keys.update(turn["progress"])

    def record_turn(progress):
        nonlocal turns, idle_turns
        new = progress - progress_keys
        progress_keys.update(new)
        turns += 1
        idle_turns = 0 if new else idle_turns + 1
        return {"turn": turns, "idle_turns": idle_turns, "progress": sorted(new)}
    context_limit = int(config.get("limits", {}).get("context_compaction_bytes", 192 * 1024))
    payload_limit = max(1, int(context_limit * 0.75))

    def fixed_request_payload():
        value = {"model": model, "max_tokens": config["limits"]["max_output_tokens"],
                 "system": system, "tools": registry.definitions()}
        if "thinking" in config.get("api", {}):
            value["thinking"] = {"type": config["api"]["thinking"]}
        return value

    def recovery_summary():
        all_events = store.events(run_id)
        events = [event for event in all_events
                  if event["payload"].get("session") == session]
        summaries = []
        for event in events:
            payload = event.get("payload", {})
            if event["kind"] == "tool_result" and payload.get("name") == "save_progress":
                value = (payload.get("receipt") or {}).get("value", {})
                progress = value.get("progress", {}) if isinstance(value, dict) else {}
                if progress:
                    summaries.append("Progress: " + json.dumps(progress, ensure_ascii=True))
            elif event["kind"] == "tool_result" and payload.get("name") in {
                    "write_file", "patch_file", "commit_file", "run_cmd", "run_review_witness"}:
                receipt = payload.get("receipt") or {}
                value = receipt.get("value", {})
                compact_value = json.dumps(value, ensure_ascii=True, default=str)
                if len(compact_value) > 500:
                    compact_value = compact_value[:500] + "…"
                summaries.append(f"Receipt {payload.get('name')} error={receipt.get('is_error')}: {compact_value}")
            elif event["kind"] in {"checkpoint", "verification_receipt", "review_receipt", "agent_progress"}:
                summaries.append(f"Controller {event['kind']}: " + json.dumps(payload, ensure_ascii=True, default=str))
        controller_kinds = {"project_phase", "project_worker", "implementation_review",
                            "implementation_review_fix", "writer_native_boundary"}
        for event in all_events[-30:]:
            if event["kind"] not in controller_kinds:
                continue
            payload = event.get("payload", {})
            facts = {key: payload[key] for key in
                ("phase", "verdict", "review_round", "opportunity", "checkpoint",
                 "contract_hash", "accepted_commit") if key in payload}
            result = payload.get("result")
            if isinstance(result, dict):
                facts["result_status"] = result.get("status", result.get("verdict"))
            summaries.append(f"Controller {event['kind']}: " + json.dumps(facts, ensure_ascii=True))
        return "\n".join(summaries)[-10000:]

    def compact_context():
        def request_size(current_messages):
            request = fixed_request_payload()
            request["messages"] = current_messages
            return len(json.dumps(request, separators=(",", ":"),
                                  ensure_ascii=True).encode("utf-8"))

        if request_size(messages) <= payload_limit:
            return
        # Preserve the original task plus a controller-built recovery summary
        # and the newest complete message exchanges. The append-only event log
        # retains the full transcript and receipts.
        summary = recovery_summary()

        def recovery_messages(text):
            result = [messages[0]]
            if text:
                result.append({"role": "user", "content": "Recovered progress and controller receipts:\n" + text})
            return result

        compacted = recovery_messages(summary)
        if request_size(compacted) > payload_limit and summary:
            # Very small configured budgets may not fit the full recovery
            # summary. Retain its newest progress and controller receipts; the
            # append-only transcript remains authoritative and complete.
            marker = "[earlier recovery notes are in the full transcript]\n"
            low, high = 0, len(summary)
            best = ""
            while low <= high:
                middle = (low + high) // 2
                tail = summary[-middle:] if middle else ""
                candidate = marker + tail if tail else ""
                if request_size(recovery_messages(candidate)) <= payload_limit:
                    best = candidate
                    low = middle + 1
                else:
                    high = middle - 1
            summary = best
            compacted = recovery_messages(summary)
        start = len(messages)
        while start > 1:
            candidate_start = start - 1
            if messages[candidate_start].get("role") == "user" and candidate_start > 1:
                candidate_start -= 1
            # Measure the entire retained suffix with the exact request
            # envelope. Measuring only the next exchange can accept several
            # individually small exchanges whose combined request is too big.
            candidate_messages = compacted + messages[candidate_start:]
            if request_size(candidate_messages) > payload_limit:
                break
            start = candidate_start
        compacted.extend(messages[start:])
        messages[:] = compacted
        if request_size(compacted) > payload_limit:
            raise ValueError(f"system prompt and recovery summary exceed the configured 75% context budget "
                             f"({request_size(compacted)}>{payload_limit} bytes; "
                             f"original={request_size([messages[0]])}, summary={len(summary.encode('utf-8'))})")
        store.event(run_id, "context_checkpoint", {"schema_version": 2, "session": session,
            "summary": summary, "messages": compacted, "serialized_bytes": len(json.dumps(compacted,
                separators=(",", ":"), ensure_ascii=True).encode("utf-8"))})
    while True:
        last = messages[-1]
        pending = [b for b in last.get("content", []) if isinstance(b, dict) and b.get("type") == "tool_use"] if last["role"] == "assistant" else []
        if not pending:
            if turns >= max_turns:
                return finish(Outcome("failed", reason=f"session reached its {max_turns}-turn limit"))
            if idle_turns >= MAX_NO_PROGRESS_TURNS:
                return finish(Outcome("failed", reason=f"{MAX_NO_PROGRESS_TURNS} turns without a new source edit, "
                    "checkpoint, validation, or review witness"))
            try:
                compact_context()
            except ValueError as error:
                return finish(Outcome("failed", reason=str(error)))
            payload = {"model": model, "max_tokens": config["limits"]["max_output_tokens"],
                       "system": system, "tools": registry.definitions(), "messages": messages}
            if "thinking" in config.get("api", {}):
                payload["thinking"] = {"type": config["api"]["thinking"]}
            payload = _escape_surrogates(payload)
            request_bytes = len(json.dumps(payload, separators=(",", ":"),
                                         ensure_ascii=True).encode("utf-8"))
            if request_bytes > payload_limit:
                return finish(Outcome("failed", reason=
                    "complete model request exceeds the configured 75% context budget after compaction"))
            try:
                reservation = budget.reserve(payload, config["pricing"][model])
            except BudgetExceeded as error:
                store.event(run_id, "budget_pause", {"session": session, "reason": str(error)})
                return Outcome("budget_exhausted", reason=str(error))
            reservation["id"] = uuid.uuid4().hex
            store.event(run_id, "reservation", {"session": session, **reservation})
            try:
                request_started = time.perf_counter()
                request_bytes = len(json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8"))
                response = await request_with_retry(client, payload, config["limits"]["retry_attempts"],
                    on_retry=lambda detail: store.event(run_id, "retry", {"session": session, **detail}))
            except UncertainAPIError:
                store.event(run_id, "api_pause", {"session": session, "reservation": reservation["id"],
                    "reason": "client timeout before a response body"})
                return Outcome("api_pause", reason="client timeout before a response body")
            except (NonRetryableAPIError, RetryableAPIError) as error:
                detail = {"session": session, "type": type(error).__name__, "status": error.status}
                store.event(run_id, "api_error", detail)
                return finish(Outcome("api_error", reason=f"{type(error).__name__} (HTTP {error.status})"))
            finally:
                store.event(run_id, "api_timing", {"session": session, "request_bytes": request_bytes,
                    "elapsed_seconds": time.perf_counter() - request_started})
            try:
                usage = response["usage"]
                if any(k not in usage for k in ("input_tokens", "output_tokens")):
                    raise ValueError("API response omitted required usage")
                actual = budget.settle(reservation, usage, config["pricing"][model])
                store.event(run_id, "usage", {"session": session, "reservation": reservation["id"],
                                             "model": model, "usage": usage, **actual})
                store.event(run_id, "response", {"session": session, "stop_reason": response.get("stop_reason"),
                    "content_types": [b.get("type") for b in response["content"]]})
                append({"role": "assistant", "content": response["content"]})
            except Exception as error:
                detail = {"session": session, "type": type(error).__name__}
                reason = type(error).__name__
                if isinstance(error, (NonRetryableAPIError, RetryableAPIError)):
                    detail["status"] = error.status
                    reason += f" (HTTP {error.status})"
                store.event(run_id, "api_error", detail)
                return finish(Outcome("api_error", reason=reason))
            pending = [b for b in response["content"] if b.get("type") == "tool_use"]
            if response.get("stop_reason") == "max_tokens":
                # A truncated tool batch is not safe to execute. Preserve its
                # protocol receipts, then pause without caching a terminal
                # agent_end so a larger response limit can resume this session.
                results = []
                for block in pending:
                    identifier = block.get("id", "")
                    if not identifier:
                        return finish(Outcome("failed", reason="truncated tool call omitted its ID"))
                    receipt = store.begin_call(run_id, session, identifier, block["name"], block.get("input"))
                    if receipt is None:
                        receipt = {"is_error": True, "value": {"error": "output_limit", "detail": "Truncated response; no tool executed."}}
                        store.finish_call(run_id, session, identifier, receipt)
                    store.event(run_id, "tool_result", {"session": session, "id": identifier, "name": block["name"], "receipt": receipt})
                    results.append({"type": "tool_result", "tool_use_id": identifier, "is_error": True,
                                    "content": json.dumps(receipt["value"])})
                append({"role": "user", "content": results or "The response hit its token limit before a tool call. Continue using the provided tools after the controller adjusts the response limit."})
                store.event(run_id, "response_limit", {"session": session, "max_tokens": payload["max_tokens"]})
                return Outcome("output_limit", reason="response truncated; adjust response settings and resume this session")
            if not pending:
                if response.get("stop_reason") == "refusal":
                    return finish(Outcome("failed", reason="model refusal"))
                append({"role": "user", "content": "Continue with the provided tools. Finish using the structured submission tool."},
                       turn=record_turn(set()))
                continue
        results, terminal = [], None
        progress = set()
        source_fp = None
        for index, block in enumerate(pending):
            identifier, name, arguments = block.get("id", ""), block.get("name", ""), block.get("input")
            if not identifier:
                return finish(Outcome("failed", reason="tool call omitted its ID"))
            try:
                receipt = store.begin_call(run_id, session, identifier, name, arguments)
                if receipt is None:
                    tool_started = None
                    try:
                        # A successful terminal receipt is durable. No later tool
                        # in this response may mutate the submitted checkpoint.
                        if name == terminal_name and index != len(pending) - 1:
                            raise ValueError(f"{name} must be the final tool call in a response; "
                                             "complete the other tools and submit again")
                        tool_started = time.perf_counter()
                        value = await registry.execute(name, arguments)
                        store.event(run_id, "tool_timing", {"session": session, "name": name,
                            "elapsed_seconds": time.perf_counter() - tool_started})
                        tool_started = None
                        receipt = {"is_error": False, "value": value}
                    except Exception as error:
                        if tool_started is not None:
                            store.event(run_id, "tool_timing", {"session": session, "name": name,
                                "elapsed_seconds": time.perf_counter() - tool_started})
                            tool_started = None
                        detail = str(error)
                        if len(detail) > 2400:
                            detail = detail[:800] + "\n[controller shortened exception]\n" + detail[-1500:]
                        receipt = {"is_error": True, "value": {"error": type(error).__name__, "detail": detail}}
                    store.finish_call(run_id, session, identifier, receipt)
                store.event(run_id, "tool_result", {"session": session, "id": identifier, "name": name, "receipt": receipt})
            except Exception as error:
                return finish(Outcome("interrupted", reason=str(error)))
            results.append({"type": "tool_result", "tool_use_id": identifier,
                            "is_error": receipt["is_error"], "content": json.dumps(receipt["value"])})
            if name == terminal_name and not receipt["is_error"]:
                terminal = receipt["value"]
            if name in {"write_file", "patch_file", "request_scope", "request_native_dependencies"}:
                source_fp = None
            value = receipt.get("value", {}) if isinstance(receipt, dict) else {}
            failed = bool(receipt.get("is_error") or (isinstance(value, dict) and
                (value.get("passed") is False or value.get("timed_out") is True or
                 isinstance(value.get("returncode"), int) and value["returncode"] != 0)))
            if source_fp is None and (failed or name == "run_cmd"):
                source_fp = _writable_fingerprint(registry)
            if not failed and isinstance(value, dict):
                if name in {"write_file", "patch_file"} and value.get("changed") and value.get("sha256"):
                    progress.add(f"edit:{value['path']}:{value['sha256']}")
                elif name == "commit_file" and value.get("sha") and not value.get("unchanged"):
                    progress.add("checkpoint:" + value["sha"])
                elif name == "run_review_witness" and value.get("receipt_id"):
                    progress.add("witness:" + value["receipt_id"])
                elif name == "run_cmd":
                    progress.add("validation:" + (value.get("validation_input_sha256") or source_fp))
                elif name == "read_file":
                    # Source inspection is meaningful progress for writers and
                    # reviewers. Re-reading the same page must still count
                    # toward the idle limit so repeated reads cannot stall a run.
                    page = json.dumps([arguments.get("path"), arguments.get("start_line"),
                        arguments.get("start_byte"), value.get("content")],
                        ensure_ascii=False, separators=(",", ":"))
                    progress.add("review-read:" + hashlib.sha256(page.encode("utf-8")).hexdigest())
            if isinstance(value, dict):
                signature_value = {key: value.get(key) for key in ("error", "blocker", "returncode", "timed_out", "passed") if key in value}
                detail = value.get("detail") or value.get("output") or ""
                signature_value["detail"] = str(detail)[-1200:]
            else:
                signature_value = str(value)[-1200:]
            key = hashlib.sha256(json.dumps([name, arguments], sort_keys=True,
                separators=(",", ":"), default=str).encode()).hexdigest()
            previous = retry_state.get(key)
            if not failed:
                retry_state.pop(key, None)
            else:
                failure_fp = hashlib.sha256(json.dumps(signature_value, sort_keys=True,
                    separators=(",", ":"), default=str).encode()).hexdigest()
                streak = (int(previous.get("streak", 0)) + 1 if previous and
                    previous.get("source_fingerprint") == source_fp and
                    previous.get("failure_fingerprint") == failure_fp else 1)
                retry_state[key] = {"name": name, "streak": streak,
                    "source_fingerprint": source_fp, "failure_fingerprint": failure_fp}
        append({"role": "user", "content": results}, turn=record_turn(progress))
        store.event(run_id, "tool_retry_state", {"session": session, "state": retry_state})
        if terminal is not None:
            return finish(Outcome("submitted", terminal))
        if any(item.get("streak", 0) >= 3 for item in retry_state.values()):
            return finish(Outcome("failed", reason="three consecutive equivalent tool failures on unchanged source"))
