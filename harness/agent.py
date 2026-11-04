"""Small injectable Messages/tool loop; workflow orchestration lives elsewhere."""
from __future__ import annotations
from dataclasses import dataclass
import json
import uuid
from .budget import BudgetExceeded
from .llm import request_with_retry


@dataclass
class Outcome:
    status: str
    result: dict | None = None
    reason: str = ""


async def run_agent(client, registry, store, run_id, session, system, prompt, model, config, budget):
    events = store.events(run_id)
    own = [e for e in events if e["payload"].get("session") == session]
    completed = [e for e in own if e["kind"] == "agent_end"]
    if completed:
        return Outcome(**completed[-1]["payload"]["outcome"])
    reservations = {e["payload"]["id"] for e in own if e["kind"] == "reservation"}
    settled = {e["payload"]["reservation"] for e in own if e["kind"] == "usage"}
    if reservations - settled:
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
    terminal_name = "submit_review" if registry.reviewer else "submit_result"
    # A crash after the terminal tool receipt does not require another API call.
    for event in reversed(own):
        if event["kind"] == "tool_result" and event["payload"].get("name") == terminal_name:
            receipt = event["payload"]["receipt"]
            if not receipt["is_error"]:
                return finish(Outcome("submitted", receipt["value"]))
    while True:
        last = messages[-1]
        pending = [b for b in last.get("content", []) if isinstance(b, dict) and b.get("type") == "tool_use"] if last["role"] == "assistant" else []
        if not pending:
            payload = {"model": model, "max_tokens": config["limits"]["max_output_tokens"],
                       "system": system, "tools": registry.definitions(), "messages": messages}
            try:
                reservation = budget.reserve(payload, config["pricing"][model])
            except BudgetExceeded as error:
                return finish(Outcome("budget_exhausted", reason=str(error)))
            reservation["id"] = uuid.uuid4().hex
            store.event(run_id, "reservation", {"session": session, **reservation})
            try:
                response = await request_with_retry(client, payload, config["limits"]["retry_attempts"],
                    on_retry=lambda detail: store.event(run_id, "retry", {"session": session, **detail}))
                usage = response["usage"]
                if any(k not in usage for k in ("input_tokens", "output_tokens")):
                    raise ValueError("API response omitted required usage")
                actual = budget.settle(reservation, usage, config["pricing"][model])
                store.event(run_id, "usage", {"session": session, "reservation": reservation["id"],
                                             "model": model, "usage": usage, **actual})
                append({"role": "assistant", "content": response["content"]})
            except Exception as error:
                store.event(run_id, "api_error", {"session": session, "type": type(error).__name__})
                return finish(Outcome("api_error", reason=type(error).__name__))
            pending = [b for b in response["content"] if b.get("type") == "tool_use"]
            if not pending:
                if response.get("stop_reason") == "refusal":
                    return finish(Outcome("failed", reason="model refusal"))
                append({"role": "user", "content": "Continue with the provided tools. Finish using the structured submission tool."})
                continue
        results, terminal = [], None
        for block in pending:
            identifier, name, arguments = block.get("id", ""), block.get("name", ""), block.get("input")
            if not identifier:
                return finish(Outcome("failed", reason="tool call omitted its ID"))
            try:
                receipt = store.begin_call(run_id, session, identifier, name, arguments)
                if receipt is None:
                    try:
                        value = await registry.execute(name, arguments)
                        receipt = {"is_error": False, "value": value}
                    except Exception as error:
                        receipt = {"is_error": True, "value": {"error": type(error).__name__, "detail": str(error)[:2000]}}
                    store.finish_call(run_id, session, identifier, receipt)
                store.event(run_id, "tool_result", {"session": session, "id": identifier, "name": name, "receipt": receipt})
            except Exception as error:
                return finish(Outcome("interrupted", reason=str(error)))
            results.append({"type": "tool_result", "tool_use_id": identifier,
                            "is_error": receipt["is_error"], "content": json.dumps(receipt["value"])})
            if name == terminal_name and not receipt["is_error"]:
                terminal = receipt["value"]
        append({"role": "user", "content": results})
        if terminal is not None:
            return finish(Outcome("submitted", terminal))
