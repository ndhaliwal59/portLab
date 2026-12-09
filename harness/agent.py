"""Small injectable Messages/tool loop; workflow orchestration lives elsewhere."""
from __future__ import annotations
from dataclasses import dataclass
import hashlib
import json
import time
import uuid
import hashlib
from .budget import BudgetExceeded
from .llm import NonRetryableAPIError, RetryableAPIError, UncertainAPIError, request_with_retry

MAX_SESSION_TURNS = 60
MAX_NO_PROGRESS_TURNS = 12
WRITER_WARNING_TURNS = 8
MAX_WRITER_INSPECTION_TURNS = 24
MAX_REVIEW_READS_WITHOUT_WITNESS = 16


class _ReviewCadence:
    """Persist inspection scheduling through the existing append-only receipts."""
    def __init__(self, events=()):
        self.reads = 0
        self.witnesses = set()
        self.calls = set()
        for event in events:
            if event.get('kind') == 'tool_result':
                payload = event['payload']
                self.observe(payload.get('id'), payload.get('name'), payload.get('receipt', {}))

    def observe(self, identifier, name, receipt):
        if identifier in self.calls:
            return
        self.calls.add(identifier)
        value = receipt.get('value') or {}
        if receipt.get('is_error') or not isinstance(value, dict):
            return
        if name == 'read_file':
            self.reads += 1
        if name == 'run_review_witness' and value.get('receipt_id') and value.get('stable') and not value.get('inconclusive'):
            key = value.get('witness_hash')
            invalid = any(isinstance(outcome, dict) and (
                outcome.get('reason') == 'invalid-witness' or
                outcome.get('exception') == 'builtins.ValueError' and
                str(outcome.get('message', '')).startswith(('witness syntax', 'witness subclasses',
                    'witness classes', 'witness calls', 'witness must', 'private and dunder',
                    'private names', 'probe signature')))
                for rows in value.get('outcomes', {}).values()
                for outcome in (rows if isinstance(rows, list) else [rows]))
            if key and key not in self.witnesses and not invalid:
                self.witnesses.add(key)
                self.reads = 0

    @property
    def needs_witness(self):
        return self.reads >= MAX_REVIEW_READS_WITHOUT_WITNESS


class _ReadCoverage:
    """Credit newly inspected bytes, not differently paginated copies of them."""
    def __init__(self):
        self.ranges = {}

    def observe(self, path, value):
        from pathlib import Path
        content, digest, start = value.get("content"), value.get("sha256"), value.get("start_byte")
        if not content or not digest or type(start) is not int:
            return None
        path = Path(path).as_posix()
        end = start + len(content.encode("utf-8"))
        key = (path, digest)
        prior = self.ranges.get(key, [])
        uncovered, cursor = [], start
        for left, right in prior:
            if right <= cursor:
                continue
            if left >= end:
                break
            if left > cursor:
                uncovered.append([cursor, min(left, end)])
            cursor = max(cursor, right)
        if cursor < end:
            uncovered.append([cursor, end])
        merged = []
        for left, right in sorted([*prior, [start, end]]):
            if merged and left <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], right)
            else:
                merged.append([left, right])
        self.ranges[key] = merged
        return [path, digest, uncovered] if uncovered else None

    def summary(self):
        return [{"path": path, "sha256": digest, "byte_ranges": ranges[-6:],
                 "covered_bytes": sum(right - left for left, right in ranges)}
                for (path, digest), ranges in list(self.ranges.items())[-16:]]


def _review_recovery_summary(events):
    """Retain review coverage and witness conclusions rather than truncated raw JSON."""
    calls, coverage, witnesses = {}, {}, {}
    invalid = 0
    for event in events:
        payload = event.get("payload", {})
        if event.get("kind") == "message":
            content = payload.get("message", {}).get("content", [])
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    calls[block["id"]] = block.get("input", {})
        if event.get("kind") != "tool_result":
            continue
        name = payload.get("name")
        receipt = payload.get("receipt") or {}
        value = receipt.get("value") or {}
        if not isinstance(value, dict):
            continue
        arguments = calls.get(payload.get("id"), {})
        if name == "read_file" and not receipt.get("is_error"):
            path = arguments.get("path", "unknown")
            entry = coverage.setdefault(path, {"path": path, "pages": []})
            page = [value.get("start_line"), value.get("next_line"),
                    value.get("start_byte"), value.get("next_byte")]
            if page not in entry["pages"]:
                entry["pages"].append(page)
        if name == "run_review_witness":
            if receipt.get("is_error") or not value.get("receipt_id"):
                invalid += 1
                continue
            witnesses[value["receipt_id"]] = {key: value.get(key) for key in
                ("receipt_id", "witness_hash", "stable", "inconclusive", "reproducible_difference")}
            # Older receipts encoded rejected syntax as a ValueError on both
            # sides. Do not turn those legacy tool failures into matching tests.
            invalid_outcome = any(isinstance(outcome, dict) and (
                outcome.get("reason") == "invalid-witness" or
                outcome.get("exception") == "builtins.ValueError" and
                str(outcome.get("message", "")).startswith(("witness syntax", "witness subclasses",
                    "witness classes", "witness calls", "witness must", "private and dunder",
                    "private names", "probe signature")))
                for outcomes in value.get("outcomes", {}).values()
                for outcome in (outcomes if isinstance(outcomes, list) else [outcomes]))
            if invalid_outcome:
                witnesses[value["receipt_id"]].update(inconclusive=True, reproducible_difference=False)
                invalid += 1
            source = arguments.get("source", "")
            witnesses[value["receipt_id"]]["probe"] = (source if len(source) <= 320 else
                                                         source[:120] + " ... " + source[-180:])
            if value.get("reproducible_difference") or value.get("inconclusive"):
                witnesses[value["receipt_id"]]["outcomes"] = {side: json.dumps(
                    outcomes[0] if isinstance(outcomes, list) and outcomes else outcomes,
                    ensure_ascii=True, default=str)[:400]
                    for side, outcomes in value.get("outcomes", {}).items()}
    rows = list(witnesses.values())
    differences = [row for row in rows if row["reproducible_difference"]]
    others = [row for row in rows if not row["reproducible_difference"]]
    ledger = {"inspected_paths": [{"path": row["path"], "distinct_pages": len(row["pages"]),
                                   "latest_ranges": row["pages"][-3:]} for row in coverage.values()],
              "unique_witnesses": len(rows), "invalid_witness_calls": invalid,
              "reproducible_differences": len(differences),
              "matching_valid_witnesses": sum(bool(row["stable"] and not row["inconclusive"]
                  and not row["reproducible_difference"]) for row in rows),
              "witness_receipts": differences[-16:] + others[-16:],
              "receipt_artifact": "runs/bundle/review-witness-receipts.json",
              "reads_since_new_valid_witness": _ReviewCadence(events).reads,
              "read_allowance_between_witnesses": MAX_REVIEW_READS_WITHOUT_WITNESS,
              "instruction": "Use the completed coverage and receipts; matching probes cover only their tested cases. "
                  "Alternate focused source inspection with new behavioral witnesses; do not defer all probes until the end. "
                  "Do not restart review from the raw context archive. Submit a supported verdict, or "
                  "inconclusive with the specific evidence still missing. No automatic approval is permitted."}
    return "Review progress ledger: " + json.dumps(ledger, ensure_ascii=True, separators=(",", ":"))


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


def _writable_versions(registry, *, include_dependencies=False):
    jail = getattr(registry, "jail", None)
    paths = set(getattr(jail, "writable", []))
    if include_dependencies and jail is not None and getattr(registry, "dependency_granter", None):
        paths.update(jail.root / "candidate/native" / name for name in ("Cargo.toml", "Cargo.lock"))
    files = {}
    for path in sorted(paths):
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            digest = None
        files[str(path.relative_to(jail.root))] = digest
    return files


def _fingerprint(files):
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def _writable_fingerprint(registry):
    return hashlib.sha256(json.dumps(list(_writable_versions(registry).items())).encode()).hexdigest()


def _writer_validation_summary(value):
    """Keep verdicts ahead of large raw smoke evidence during compaction."""
    keys = ("passed", "returncode", "timed_out", "outputs_equivalent", "native_calls_verified",
            "candidate_wheel_sha256", "validation_input_sha256", "reused", "reason", "error")
    summary = {key: value[key] for key in keys if key in value}
    for key in ("native_call_diagnostics", "output_mismatches", "failures"):
        if value.get(key):
            summary[key] = [str(item)[:600] for item in value[key][:2]]
    performance = value.get('performance')
    if isinstance(performance, dict):
        summary['performance'] = {'pair_runtime_improvement_percent': performance.get('pair_runtime_improvement_percent'),
            'regressed_case_timings': [row for row in performance.get('case_timings', [])
                                      if row.get('repeated_regression')][:2]}
    return summary or value


@dataclass
class Outcome:
    status: str
    result: dict | None = None
    reason: str = ""


async def run_agent(client, registry, store, run_id, session, system, prompt, model, config, budget,
                    *, max_turns=MAX_SESSION_TURNS, context=None):
    """Run one tool loop. ``context`` may carry role/round/region_id labels."""
    context = context if isinstance(context, dict) else {}
    labels = {key: context.get(key) for key in ("role", "round", "region_id")
              if context.get(key) is not None}
    started_at = time.time()
    prompt_bytes = len(prompt.encode("utf-8")) if isinstance(prompt, str) else len(json.dumps(prompt).encode())
    prompt_sha = hashlib.sha256(prompt.encode("utf-8") if isinstance(prompt, str) else
                                json.dumps(prompt, sort_keys=True).encode()).hexdigest()

    def session_events():
        return (store.session_events(run_id, session) if hasattr(store, "session_events") else
                [e for e in store.events(run_id) if e["payload"].get("session") == session])

    own = session_events()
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

    heartbeat = {"at": 0.0, "count": 0}

    def session_snapshot():
        own = session_events()
        usage = [e["payload"] for e in own if e["kind"] == "usage"]
        return (sum(int(row.get("tokens", 0) or 0) for row in usage),
                round(sum(float(row.get("cost", 0) or 0) for row in usage), 8),
                sum(1 for e in own if e["kind"] == "reservation"),
                next((e["payload"].get("name") for e in reversed(own)
                      if e["kind"] == "tool_result"), None))

    def session_end(outcome):
        tokens, cost, turns, terminal_tool = session_snapshot()
        store.event(run_id, "agent_session", {
            "event": "end", "session": session,
            "role": context.get("role"), "model": model,
            "round": context.get("round"), "region_id": context.get("region_id"),
            "status": getattr(outcome, "status", None), "turns": turns, "tokens": tokens,
            "cost_usd": cost, "duration_seconds": round(time.time() - started_at, 3),
            "terminal_tool": terminal_tool,
            "prompt_sha256": prompt_sha, "prompt_bytes": prompt_bytes})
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

    if not any(e["kind"] == "agent_session" and
               e["payload"].get("event") == "start" and
               e["payload"].get("session") == session for e in own):
        store.event(run_id, "agent_session", {
            "event": "start", "session": session,
            "role": context.get("role"), "model": model,
            "round": context.get("round"), "region_id": context.get("region_id"),
            "prompt_sha256": prompt_sha, "prompt_bytes": prompt_bytes})

    def append(message, turn=None):
        messages.append(message)
        payload = {"session": session, "message": message, **labels}
        if turn is not None:
            payload["completed_turn"] = turn
        store.event(run_id, "message", payload)

    def finish(outcome):
        store.event(run_id, "agent_end", {"session": session, "outcome": outcome.__dict__, **labels})
        session_end(outcome)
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
    writer = terminal_name == "submit_result"
    review_cadence = (_ReviewCadence(own) if terminal_name == 'submit_review'
                      and 'run_review_witness' in registry.names else None)
    writer_idle = 0
    writer_action_idle = 0
    writer_changed = False
    writer_baseline = {}
    seen_candidates = {_fingerprint({})}
    for event in own:
        if event["kind"] == "tool_retry_state":
            retry_state = event["payload"].get("state", {})
        elif event["kind"] == "message" and (turn := event["payload"].get("completed_turn")):
            turns = turn["turn"]
            idle_turns = turn["idle_turns"]
            progress_keys.update(turn["progress"])
            if writer:
                writer_action_idle = turn.get("writer_action_idle_turns",
                    0 if any(key.startswith(("edit:", "checkpoint:", "validation:"))
                             for key in turn["progress"]) else writer_action_idle + 1)
            if writer and "writer_idle_turns" in turn:
                writer_idle = turn["writer_idle_turns"]
                writer_changed |= turn["writer_changed"]
                seen_candidates.add(turn["candidate_fingerprint"])
            elif writer:
                edited = any(key.startswith("edit:") for key in turn["progress"])
                writer_changed |= edited
                writer_idle = 0 if edited else writer_idle + 1
        elif writer and event["kind"] == "writer_baseline":
            writer_baseline.update(event["payload"]["files"])
        elif writer and event["kind"] == "tool_result":
            payload = event["payload"]
            receipt = payload["receipt"]
            if (payload["name"] in {"write_file", "patch_file", "request_native_dependencies"}
                    and not receipt["is_error"]):
                writer_changed |= bool(receipt["value"].get("changed"))

    read_coverage = _ReadCoverage()
    if writer:
        calls = {}
        completed_seq = max((e["seq"] for e in own if e.get("payload", {}).get("completed_turn")), default=-1)
        for event in own:
            if event["seq"] > completed_seq:
                continue
            payload = event.get("payload", {})
            if event["kind"] == "message":
                content = payload.get("message", {}).get("content", [])
                for block in content if isinstance(content, list) else []:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        calls[block["id"]] = block.get("input", {})
            elif event["kind"] == "tool_result" and payload.get("name") == "read_file":
                receipt = payload.get("receipt") or {}
                if not receipt.get("is_error"):
                    read_coverage.observe(calls.get(payload.get("id"), {}).get("path", "unknown"),
                                          receipt.get("value") or {})

    def candidate_fingerprint():
        versions = _writable_versions(registry, include_dependencies=True)
        additions = {path: digest for path, digest in versions.items() if path not in writer_baseline}
        if additions:
            store.event(run_id, "writer_baseline", {"session": session, "files": additions})
            writer_baseline.update(additions)
        return _fingerprint({path: digest for path, digest in versions.items() if writer_baseline[path] != digest})

    if writer:
        candidate_fingerprint()  # Persist the initial bytes before any model tools run.

    def record_turn(progress):
        nonlocal turns, idle_turns, writer_idle, writer_changed, writer_action_idle
        new = progress - progress_keys
        progress_keys.update(new)
        turns += 1
        idle_turns = 0 if new else idle_turns + 1
        turn = {"turn": turns, "idle_turns": idle_turns, "progress": sorted(new)}
        if writer:
            fingerprint = candidate_fingerprint()
            fresh = fingerprint not in seen_candidates
            seen_candidates.add(fingerprint)
            writer_changed |= fresh
            writer_idle = idle_turns
            writer_action_idle = (0 if any(key.startswith(("edit:", "checkpoint:", "validation:"))
                                         for key in new) else writer_action_idle + 1)
            turn.update(writer_idle_turns=writer_idle, writer_changed=writer_changed,
                        candidate_fingerprint=fingerprint, writer_action_idle_turns=writer_action_idle)
        return turn

    def complete_turn(content, progress):
        turn = record_turn(progress)
        if writer and writer_action_idle in {18, MAX_WRITER_INSPECTION_TURNS}:
            warning = (f"{writer_action_idle} turns without a new edit, checkpoint, or validation. "
                       "Use the inspected source and saved plan to make the smallest useful edit, "
                       "validate it, or submit a specific skip/blocker. "
                       "After 24 such turns, further reads pause until new implementation or validation progress.")
            content = ([*content, {"type": "text", "text": warning}] if isinstance(content, list)
                       else content + "\n" + warning)
        if writer and writer_idle == WRITER_WARNING_TURNS:
            warning = (f"The candidate has not reached a new state in {writer_idle} turns. "
                       f"You have {MAX_NO_PROGRESS_TURNS - writer_idle} turns left to make a focused edit "
                       "or submit a specific skip or blocker.")
            content = ([*content, {"type": "text", "text": warning}] if isinstance(content, list)
                       else content + "\n" + warning)
        append({"role": "user", "content": content}, turn=turn)

    def writer_stall(reason):
        return finish(Outcome("failed", result={"writer_stall": True,
            "candidate_changed": writer_changed, "turns": turns, "idle_turns": writer_idle}, reason=reason))

    context_limit = int(config.get("limits", {}).get("context_compaction_bytes", 192 * 1024))
    payload_limit = max(1, int(context_limit * 0.75))
    review_decision_turn = max(1, max_turns - 6)
    review_decision_requested = any(event["kind"] == "review_decision_requested" for event in own)

    def review_decision_only():
        return terminal_name == "submit_review" and turns >= review_decision_turn

    def tool_definitions():
        definitions = registry.definitions()
        if review_cadence and review_cadence.needs_witness:
            definitions = [row for row in definitions if row['name'] != 'read_file']
        if writer and writer_action_idle >= MAX_WRITER_INSPECTION_TURNS:
            definitions = [row for row in definitions if row["name"] != "read_file"]
        return ([row for row in definitions if row["name"] == terminal_name]
                if review_decision_only() else definitions)

    def fixed_request_payload():
        value = {"model": model, "max_tokens": config["limits"]["max_output_tokens"],
                 "system": system, "tools": tool_definitions()}
        if "thinking" in config.get("api", {}):
            value["thinking"] = {"type": config["api"]["thinking"]}
        return value

    def recovery_summary():
        events = (store.session_events(run_id, session) if hasattr(store, "session_events") else
                  [event for event in store.events(run_id) if event["payload"].get("session") == session])
        if terminal_name == "submit_review":
            return _review_recovery_summary(events)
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
                if writer and payload.get("name") == "run_cmd" and isinstance(value, dict):
                    value = _writer_validation_summary(value)
                compact_value = json.dumps(value, ensure_ascii=True, default=str)
                limit = 1200 if writer and payload.get('name') == 'run_cmd' else 500
                if len(compact_value) > limit:
                    compact_value = compact_value[:limit] + "…"
                summaries.append(f"Receipt {payload.get('name')} error={receipt.get('is_error')}: {compact_value}")
            elif event["kind"] in {"checkpoint", "verification_receipt", "review_receipt", "agent_progress"}:
                summaries.append(f"Controller {event['kind']}: " + json.dumps(payload, ensure_ascii=True, default=str))
        controller_kinds = {"project_phase", "project_worker", "implementation_review",
                            "implementation_review_fix", "writer_native_boundary"}
        for event in store.events(run_id, controller_kinds)[-30:]:
            payload = event.get("payload", {})
            facts = {key: payload[key] for key in
                ("phase", "verdict", "review_round", "opportunity", "checkpoint",
                 "contract_hash", "accepted_commit") if key in payload}
            result = payload.get("result")
            if isinstance(result, dict):
                facts["result_status"] = result.get("status", result.get("verdict"))
            summaries.append(f"Controller {event['kind']}: " + json.dumps(facts, ensure_ascii=True))
        history = "\n".join(summaries)[-6000:]
        if writer:
            history += "\nWriter inspection ledger: " + json.dumps({
                "turns_used": turns, "turn_limit": max_turns,
                "turns_without_implementation_or_validation": writer_action_idle,
                "changed_paths": sorted(path for path, digest in _writable_versions(registry,
                    include_dependencies=True).items() if writer_baseline.get(path) != digest),
                "inspected_source": read_coverage.summary(),
                "instruction": "changed_paths records actual edits relative to this session's starting candidate. "
                    "Continue those edits and the latest validation verdict; the initial failing diagnostic is "
                    "historical after a newer validated fix. Submit done when the current checks pass. "
                    "Covered byte ranges need not be read again unless their source changed. "
                    "Reads alone cannot extend implementation indefinitely."},
                separators=(",", ":"))
        return history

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
            if writer and writer_idle >= MAX_NO_PROGRESS_TURNS:
                return writer_stall(f"{writer_idle} turns without new inspection, edits, checkpoints, or validation")
            if turns >= max_turns:
                return finish(Outcome("failed", reason=f"session reached its {max_turns}-turn limit"))
            if review_decision_only() and not review_decision_requested:
                append({"role": "user", "content":
                    "The inspection budget is complete. The remaining turns are reserved for submit_review. "
                    "Use the inspected code and witness receipts to approve or report evidence-backed changes. "
                    "If essential evidence is still missing, submit inconclusive with a specific reason; "
                    "do not approve solely to finish.\n" + recovery_summary()})
                store.event(run_id, "review_decision_requested", {"session": session, "turn": turns})
                review_decision_requested = True
            if not writer and idle_turns >= MAX_NO_PROGRESS_TURNS:
                return finish(Outcome("failed", reason=f"{MAX_NO_PROGRESS_TURNS} turns without a new source edit, "
                    "checkpoint, validation, or review witness"))
            try:
                compact_context()
            except ValueError as error:
                return finish(Outcome("failed", reason=str(error)))
            payload = {"model": model, "max_tokens": config["limits"]["max_output_tokens"],
                       "system": system, "tools": tool_definitions(), "messages": messages}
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
                store.event(run_id, "budget_pause", {"session": session, "reason": str(error), **labels})
                outcome = Outcome("budget_exhausted", reason=str(error))
                session_end(outcome)
                return outcome
            reservation["id"] = uuid.uuid4().hex
            store.event(run_id, "reservation", {"session": session, **reservation, **labels})
            try:
                request_started = time.perf_counter()
                request_bytes = len(json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8"))
                response = await request_with_retry(client, payload, config["limits"]["retry_attempts"],
                    on_retry=lambda detail: store.event(run_id, "retry", {"session": session, **detail, **labels}))
            except UncertainAPIError:
                store.event(run_id, "api_pause", {"session": session, "reservation": reservation["id"],
                    "reason": "client timeout before a response body", **labels})
                outcome = Outcome("api_pause", reason="client timeout before a response body")
                session_end(outcome)
                return outcome
            except (NonRetryableAPIError, RetryableAPIError) as error:
                detail = {"session": session, "type": type(error).__name__, "status": error.status, **labels}
                store.event(run_id, "api_error", detail)
                return finish(Outcome("api_error", reason=f"{type(error).__name__} (HTTP {error.status})"))
            finally:
                store.event(run_id, "api_timing", {"session": session, "request_bytes": request_bytes,
                    "elapsed_seconds": time.perf_counter() - request_started, **labels})
            try:
                usage = response["usage"]
                if any(k not in usage for k in ("input_tokens", "output_tokens")):
                    raise ValueError("API response omitted required usage")
                actual = budget.settle(reservation, usage, config["pricing"][model])
                store.event(run_id, "usage", {"session": session, "reservation": reservation["id"],
                                             "model": model, "usage": usage, **actual, **labels})
                store.event(run_id, "response", {"session": session, "stop_reason": response.get("stop_reason"),
                    "content_types": [b.get("type") for b in response["content"]], **labels})
                append({"role": "assistant", "content": response["content"]})
            except Exception as error:
                detail = {"session": session, "type": type(error).__name__, **labels}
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
                    store.event(run_id, "tool_result", {"session": session, "id": identifier, "name": block["name"], "receipt": receipt, **labels})
                    results.append({"type": "tool_result", "tool_use_id": identifier, "is_error": True,
                                    "content": json.dumps(receipt["value"])})
                content = results or "The response hit its token limit before a tool call. Continue using the provided tools after the controller adjusts the response limit."
                if writer:
                    complete_turn(content, set())
                else:
                    append({"role": "user", "content": content})
                store.event(run_id, "response_limit", {"session": session, "max_tokens": payload["max_tokens"], **labels})
                if writer and writer_idle >= MAX_NO_PROGRESS_TURNS:
                    return writer_stall(f"{writer_idle} turns without new inspection, edits, checkpoints, or validation")
                outcome = Outcome("output_limit", reason="response truncated; adjust response settings and resume this session")
                session_end(outcome)
                return outcome
            if not pending:
                if response.get("stop_reason") == "refusal":
                    return finish(Outcome("failed", reason="model refusal"))
                complete_turn("Continue with the provided tools. Finish using the structured submission tool.", set())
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
                        if review_decision_only() and name != terminal_name:
                            raise PermissionError("review inspection budget is complete; submit_review with "
                                                  "a supported verdict or an explicit inconclusive reason")
                        if writer and writer_action_idle >= MAX_WRITER_INSPECTION_TURNS and name == "read_file":
                            raise PermissionError("writer inspection allowance is complete; use the saved source "
                                "coverage to edit, validate, or submit a specific skip/blocker")
                        if review_cadence and review_cadence.needs_witness and name == 'read_file':
                            raise PermissionError('Run a new conclusive run_review_witness probe against an '
                                'inspected public boundary before more reads. Sixteen source reads without '
                                'a valid new witness exhaust the inspection allowance. Invalid, inconclusive '
                                'and repeated probes do not renew it. A supported inconclusive verdict remains available.')
                        # A successful terminal receipt is durable. No later tool
                        # in this response may mutate the submitted checkpoint.
                        if name == terminal_name and index != len(pending) - 1:
                            raise ValueError(f"{name} must be the final tool call in a response; "
                                             "complete the other tools and submit again")
                        tool_started = time.perf_counter()
                        if name in {"run_cmd", "commit_file"} or name.startswith("submit_"):
                            target = None
                            if isinstance(arguments, dict):
                                target = (arguments.get("command_id") or arguments.get("path"))
                            store.event_telemetry(run_id, "tool_started", {
                                "session": session, "name": name, "target": target,
                                "round": context.get("round"),
                                "region_id": context.get("region_id")})
                        previous_head = (registry.git.head() if name == "commit_file"
                                         and getattr(registry, "git", None) else None)
                        value = await registry.execute(name, arguments)
                        elapsed_tool = time.perf_counter() - tool_started
                        store.event(run_id, "tool_timing", {"session": session, "name": name,
                            "elapsed_seconds": elapsed_tool, **labels})
                        if elapsed_tool >= 15:
                            now = time.time()
                            if now - heartbeat["at"] >= 15 and heartbeat["count"] < 40:
                                heartbeat["at"] = now
                                heartbeat["count"] += 1
                                store.event_telemetry(run_id, "heartbeat", {
                                    "stage": name,
                                    "detail": (value.get("command_id") if isinstance(value, dict) else None),
                                    "elapsed_seconds": round(elapsed_tool, 3),
                                    "session": session, "round": context.get("round"),
                                    "region_id": context.get("region_id")})
                        if (name == "commit_file" and previous_head and
                                isinstance(value, dict) and not value.get("unchanged")):
                            try:
                                stat = registry.git.diffstat(previous_head)
                            except Exception:
                                stat = {"files": [], "insertions": 0, "deletions": 0}
                            store.event(run_id, "checkpoint", {
                                "session": session, "round": context.get("round"),
                                "region_id": context.get("region_id"),
                                "base": previous_head, "commit": value.get("sha"),
                                "message": (arguments or {}).get("message"),
                                "files": stat.get("files", []),
                                "insertions": stat.get("insertions", 0),
                                "deletions": stat.get("deletions", 0)})
                        tool_started = None
                        receipt = {"is_error": False, "value": value}
                    except Exception as error:
                        if tool_started is not None:
                            store.event(run_id, "tool_timing", {"session": session, "name": name,
                                "elapsed_seconds": time.perf_counter() - tool_started, **labels})
                            tool_started = None
                        detail = (error.message + "; check the declared tool schema"
                                  if type(error).__name__ == "ValidationError" and hasattr(error, "message")
                                  else str(error))
                        if len(detail) > 2400:
                            detail = detail[:800] + "\n[controller shortened exception]\n" + detail[-1500:]
                        receipt = {"is_error": True, "value": {"error": type(error).__name__, "detail": detail}}
                    store.finish_call(run_id, session, identifier, receipt)
                store.event(run_id, "tool_result", {"session": session, "id": identifier, "name": name, "receipt": receipt, **labels})
            except Exception as error:
                return finish(Outcome("interrupted", reason=str(error)))
            results.append({"type": "tool_result", "tool_use_id": identifier,
                            "is_error": receipt["is_error"], "content": json.dumps(receipt["value"])})
            if review_cadence:
                review_cadence.observe(identifier, name, receipt)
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
                if writer and name == "request_scope":
                    candidate_fingerprint()  # Bind newly granted files before a later tool can edit them.
                if writer and name == "request_native_dependencies":
                    writer_changed |= bool(value.get("changed"))
                if name in {"write_file", "patch_file"} and value.get("changed") and value.get("sha256"):
                    progress.add(f"edit:{value['path']}:{value['sha256']}")
                    writer_changed |= writer
                elif name == "commit_file" and value.get("sha") and not value.get("unchanged"):
                    progress.add("checkpoint:" + value["sha"])
                elif name == "run_review_witness" and value.get("receipt_id"):
                    progress.add("witness:" + value["receipt_id"])
                elif name == "run_cmd":
                    validation = json.dumps([arguments, value.get("validation_input_sha256") or source_fp],
                                            sort_keys=True, separators=(",", ":"))
                    progress.add("validation:" + hashlib.sha256(validation.encode()).hexdigest())
                elif name == "read_file":
                    if writer:
                        page = read_coverage.observe(arguments.get("path", "unknown"), value)
                    else:
                        page = [arguments.get("path"), arguments.get("start_line"),
                                arguments.get("start_byte"), value.get("content")]
                    if page is not None:
                        encoded = json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                        progress.add(("source-read:" if writer else "review-read:") + hashlib.sha256(encoded).hexdigest())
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
        complete_turn(results, progress)
        store.event(run_id, "tool_retry_state", {"session": session, "state": retry_state})
        if terminal is not None:
            return finish(Outcome("submitted", terminal))
        if writer and writer_idle >= MAX_NO_PROGRESS_TURNS:
            return writer_stall(f"{writer_idle} turns without new inspection, edits, checkpoints, or validation")
        if any(item.get("streak", 0) >= 3 for item in retry_state.values()):
            reason = "three consecutive equivalent tool failures on unchanged source"
            return writer_stall(reason) if writer else finish(Outcome("failed", reason=reason))
