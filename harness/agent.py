"""Small injectable Messages/tool loop; workflow orchestration lives elsewhere."""
from __future__ import annotations
from dataclasses import dataclass
import json
import time
import uuid
from collections import Counter
from .budget import BudgetExceeded
from .tools import ResearchClosed
from .llm import NonRetryableAPIError, RetryableAPIError, UncertainAPIError, request_with_retry


@dataclass
class Outcome:
    status: str
    result: dict | None = None
    reason: str = ""


async def run_agent(client, registry, store, run_id, session, system, prompt, model, config, budget):
    events = store.events(run_id)
    own = [e for e in events if e["payload"].get("session") == session]
    completed = [e for e in own if e["kind"] == "agent_end" and
                 e["payload"]["outcome"]["status"] not in {"budget_exhausted", "output_limit"}]
    if completed:
        return Outcome(**completed[-1]["payload"]["outcome"])
    reservations = {e["payload"]["id"] for e in own if e["kind"] == "reservation"}
    settled = {e["payload"]["reservation"] for e in own if e["kind"] == "usage"}
    abandoned = {e["payload"]["reservation"] for e in own if e["kind"] == "abandoned_request"}
    if reservations - settled - abandoned:
        return Outcome("interrupted", reason="unsettled API request; inspect before resuming")
    messages = [e["payload"]["message"] for e in own if e["kind"] == "message"]

    def append(message):
        messages.append(message)
        store.event(run_id, "message", {"session": session, "message": message})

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
    rejected_submissions = Counter()
    while True:
        last = messages[-1]
        pending = [b for b in last.get("content", []) if isinstance(b, dict) and b.get("type") == "tool_use"] if last["role"] == "assistant" else []
        if not pending:
            payload = {"model": model, "max_tokens": config["limits"]["max_output_tokens"],
                       "system": system, "tools": registry.definitions(), "messages": messages}
            if "thinking" in config.get("api", {}):
                payload["thinking"] = {"type": config["api"]["thinking"]}
            try:
                reservation = budget.reserve(payload, config["pricing"][model])
            except BudgetExceeded as error:
                store.event(run_id, "budget_pause", {"session": session, "reason": str(error)})
                return Outcome("budget_exhausted", reason=str(error))
            reservation["id"] = uuid.uuid4().hex
            store.event(run_id, "reservation", {"session": session, **reservation})
            try:
                request_started = time.perf_counter()
                request_bytes = len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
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
                append({"role": "user", "content": "Continue with the provided tools. Finish using the structured submission tool."})
                continue
        results, terminal, closed = [], None, None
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
                    except ResearchClosed as error:
                        if tool_started is not None:
                            store.event(run_id, "tool_timing", {"session": session, "name": name,
                                "elapsed_seconds": time.perf_counter() - tool_started})
                            tool_started = None
                        closed = error
                        receipt = {"is_error": True, "value": {"error": "ResearchClosed", "detail": str(error)[:2000]}}
                    except Exception as error:
                        if tool_started is not None:
                            store.event(run_id, "tool_timing", {"session": session, "name": name,
                                "elapsed_seconds": time.perf_counter() - tool_started})
                            tool_started = None
                        receipt = {"is_error": True, "value": {"error": type(error).__name__, "detail": str(error)[:2000]}}
                    store.finish_call(run_id, session, identifier, receipt)
                store.event(run_id, "tool_result", {"session": session, "id": identifier, "name": name, "receipt": receipt})
            except Exception as error:
                return finish(Outcome("interrupted", reason=str(error)))
            results.append({"type": "tool_result", "tool_use_id": identifier,
                            "is_error": receipt["is_error"], "content": json.dumps(receipt["value"])})
            if receipt["is_error"]:
                signature = json.dumps([name, arguments], sort_keys=True, separators=(",", ":"))
                rejected_submissions[signature] += 1
            if name == terminal_name and not receipt["is_error"]:
                terminal = receipt["value"]
            if closed is not None:
                break
        append({"role": "user", "content": results})
        if closed is not None:
            return finish(Outcome("research_closed", reason=str(closed)))
        if max(rejected_submissions.values(), default=0) >= 3:
            return finish(Outcome("failed", reason="three identical tool submissions were rejected"))
        if terminal is not None:
            return finish(Outcome("submitted", terminal))
