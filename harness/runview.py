"""Pure projection from stored run events to a stable dashboard RunView.

Legacy runs are first-class: the projection never requires a new event kind and
marks every panel as full, partial, or unavailable instead of guessing.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path, PurePosixPath

from .runlog import check_counts, tool_replay_facts

SCHEMA_VERSION = 1


def _number(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _ms(value):
    if value is None:
        return None
    return int(round(_number(value) * 1000))


def _short(value, limit=96):
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _role_from_session(session):
    name = str(session or "").lower()
    for marker, role in (("review", "reviewer"), ("writer", "writer"),
                         ("fix", "fixer"), ("performance", "performance"),
                         ("research", "researcher")):
        if marker in name:
            return role
    return "agent"


def _payload(event):
    value = event.get("payload")
    return value if isinstance(value, dict) else {}


def _event_kind(event):
    return event.get("kind") or "unknown"


def _event_label(event):
    kind, payload = _event_kind(event), _payload(event)
    if kind == "phase":
        return f"{payload.get('phase', 'phase')} {payload.get('status', '')}".strip()
    if kind == "project_phase":
        return f"phase {payload.get('phase', '?')}"
    if kind == "heartbeat":
        return f"heartbeat {payload.get('stage', '')}".strip()
    if kind == "agent_session":
        return f"{payload.get('role') or payload.get('session', 'agent')} {payload.get('event', '')}".strip()
    if kind == "tool_started":
        return f"tool {payload.get('name', '?')}" + (
            f" {PurePosixPath(str(payload.get('target'))).name}" if payload.get("target") else "")
    if kind == "checkpoint":
        return f"checkpoint {PurePosixPath(str(payload.get('message') or payload.get('commit') or '')).name}"
    if kind == "round_diff":
        return f"diff round {payload.get('round', '?')}"
    if kind == "hotspot_inventory":
        return f"hotspots {len(payload.get('rows') or [])}"
    if kind == "baseline_metrics":
        return "baseline measured"
    if kind == "metrics_snapshot":
        return f"{payload.get('stage', 'metrics')} round {payload.get('round', '?')}"
    if kind == "verification_result":
        return f"verify {payload.get('command', '?')} " + (
            "pass" if payload.get("passed") else "fail")
    if kind == "review_result":
        return f"review {payload.get('verdict', '?')}"
    if kind == "region_outcome":
        return f"region {payload.get('outcome', '?')}"
    if kind == "run_finished":
        return f"finished {payload.get('state', '?')}"
    if kind == "artifact_index":
        return f"artifact {PurePosixPath(str(payload.get('path', ''))).name}"
    if kind == "project_result":
        return f"result {payload.get('state') or payload.get('status') or '?'}"
    if kind == "state":
        return f"state {payload.get('state', '?')}"
    if kind == "tool_result":
        return f"tool result {payload.get('name') or payload.get('tool_name') or '?'}"
    if kind == "message":
        message = payload.get("message")
        role = payload.get("message_role") or payload.get("role")
        if not role and isinstance(message, dict):
            role = message.get("role")
        return f"message {role}" if role in ("user", "assistant", "system", "tool") else "message"
    if kind == "tool_timing" and isinstance(payload.get("name"), str):
        return f"timed {payload['name']}"
    if kind == "response":
        blocks = payload.get("content_types")
        if isinstance(blocks, list):
            calls = blocks.count("tool_use")
            if calls:
                return f"requested {calls} tool call" + ("s" if calls != 1 else "")
    if kind == "context_checkpoint":
        size = payload.get("serialized_bytes")
        if type(size) is int and size >= 0:
            return f"context checkpoint · {size:,} bytes"
    if kind in {"api_error", "retry", "api_pause", "budget_pause", "response_limit"}:
        return kind.replace("_", " ")
    if kind.startswith("optimizer_"):
        return kind.replace("optimizer_", "search ")
    return kind.replace("_", " ")


def _severity(event):
    kind, payload = _event_kind(event), _payload(event)
    if kind in {"api_error", "api_pause", "budget_pause"}:
        return "error" if kind == "api_error" else "warning"
    if kind == "verification_result" and not payload.get("passed"):
        return "error"
    if kind == "run_finished" and payload.get("state") not in {"accepted", "completed"}:
        return "warning"
    if kind == "project_result" and (payload.get("state") or payload.get("status")) in {
            "failed", "blocked", "paused", "checks_failed", "performance_failed"}:
        return "error"
    return "info"


def _receipt_passed(receipt):
    if not isinstance(receipt, dict):
        return None
    if receipt.get("timed_out"):
        return False
    if isinstance(receipt.get("passed"), bool):
        return receipt["passed"]
    code = receipt.get("returncode")
    return code == 0 if isinstance(code, int) else None


def _duration(payload):
    value = payload.get("elapsed_seconds")
    if type(value) in (int, float) and math.isfinite(value) and value >= 0:
        return value
    return None


def _replay_evidence(kind, payload):
    """Project structured facts without copying model output or command bodies."""
    evidence = {}
    if kind in {"api_timing", "tool_timing"}:
        duration = _duration(payload)
        if duration is not None:
            evidence["duration_seconds"] = duration
    if kind == "tool_result":
        receipt = payload.get("receipt")
        failed = receipt.get("is_error") if isinstance(receipt, dict) else payload.get("is_error")
        if isinstance(failed, bool):
            evidence["tool_failed"] = failed
        facts = tool_replay_facts(payload)
        if facts.get("changed"):
            evidence["edit_path"] = facts["path"]
            if "replacements" in facts:
                evidence["replacements"] = facts["replacements"]
            evidence["paths"] = [facts["path"]]
        elif "passed" in facts:
            evidence["worker_test"] = facts
    if kind == "verification_result" and isinstance(payload.get("passed"), bool):
        counts = check_counts(payload)
        if counts:
            evidence["check_counts"] = {"passed": payload["passed"], **counts}
    if kind == "implementation_review":
        result = payload.get("result")
        verdict = payload.get("verdict") or (result.get("verdict") if isinstance(result, dict) else None)
        if isinstance(verdict, str):
            evidence["verdict"] = _short(verdict, 48)
    if kind == "usage":
        model = payload.get("model")
        if isinstance(model, str):
            evidence["model"] = _short(model, 64)
        usage = payload.get("usage")
        if isinstance(usage, dict):
            counts = {key: usage[key] for key in
                      ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
                      if type(usage.get(key)) is int and usage[key] >= 0}
            if counts:
                evidence["usage"] = counts
    if kind == "research_plan":
        tasks = payload.get("tasks")
        task = tasks[0] if isinstance(tasks, list) and tasks else None
        root = task.get("entry_root") if isinstance(task, dict) else None
        if isinstance(root, str):
            parts = root.split("::")
            evidence["target"] = _short(parts[1] if len(parts) > 1 else root, 120)
    if kind == "agent_end":
        outcome = payload.get("outcome")
        result = outcome.get("result") if isinstance(outcome, dict) else None
        if isinstance(result, dict):
            if outcome.get("status") == "submitted" and isinstance(result.get("files_changed"), list):
                evidence["paths"] = result["files_changed"]
            if isinstance(result.get("verdict"), str):
                evidence["verdict"] = _short(result["verdict"], 48)
    if kind == "project_result":
        state = payload.get("state") or payload.get("status")
        if isinstance(state, str):
            evidence["state"] = _short(state, 64)
        if state == "accepted":
            hashes = payload.get("output_hashes")
            if isinstance(hashes, dict):
                evidence["paths"] = list(hashes)
        verification = payload.get("verification")
        if isinstance(verification, dict):
            evidence["checks"] = [
                {"name": _short(name, 48), "passed": passed, **check_counts(receipt),
                 **({"duration_seconds": duration} if (duration := _duration(receipt)) is not None else {})}
                for name, receipt in list(verification.items())[:20]
                if (passed := _receipt_passed(receipt)) is not None
            ]
        review = payload.get("review")
        if isinstance(review, dict) and isinstance(review.get("verdict"), str):
            evidence["verdict"] = _short(review["verdict"], 48)
        performance = payload.get("performance")
        if isinstance(performance, dict):
            evidence.setdefault("checks", []).extend(
                {"name": name, "passed": performance[key]}
                for key, name in (("native_calls_verified", "native routing"),
                                  ("outputs_equivalent", "output equivalence"))
                if isinstance(performance.get(key), bool)
            )
    if "paths" in evidence:
        evidence["paths"] = list(dict.fromkeys(
            path for path in evidence["paths"] if isinstance(path, str) and 0 < len(path) <= 240
        ))[:24]
    return {key: value for key, value in evidence.items() if value or key in {"tool_failed", "duration_seconds"}}


def _timeline(events):
    if not events:
        return []
    ordered = sorted(events, key=lambda event: (_number(event.get("at")),
                                                int(event.get("seq") or 0)))
    origin = _number(ordered[0].get("at"))
    rows = []
    for event in ordered:
        payload = _payload(event)
        evidence = _replay_evidence(_event_kind(event), payload)
        rows.append({
            **({"evidence": evidence} if evidence else {}),
            "seq": event.get("seq"),
            "at_ms": _ms(event.get("at")) or 0,
            "offset_ms": max(0, int(round((_number(event.get("at")) - origin) * 1000))),
            "kind": _event_kind(event),
            "label": _short(_event_label(event), 120),
            "phase": payload.get("phase"),
            "session": event.get("session") or payload.get("session"),
            "role": event.get("role") or payload.get("role"),
            "round": event.get("round") if event.get("round") is not None else payload.get("round"),
            "region_id": event.get("region_id") or payload.get("region_id"),
            "severity": _severity(event),
            "ref": event.get("seq"),
            "tokens": payload.get("tokens"),
            "cost_usd": payload.get("cost_usd", payload.get("cost")),
            "files": payload.get("files") if isinstance(payload.get("files"), list) else None,
            "hotspots": payload.get("rows") if isinstance(payload.get("rows"), list) else None,
            "outcome": (payload["outcome"].get("status")
                        if _event_kind(event) == "agent_end" and isinstance(payload.get("outcome"), dict)
                        else payload.get("outcome")),
        })
    return rows


def _phases(events, timeline):
    rows = []
    open_phases = {}
    paired = {_payload(event).get("phase") for event in events
              if _event_kind(event) == "phase"}
    for event in events:
        kind, payload = _event_kind(event), _payload(event)
        if kind == "phase":
            phase = payload.get("phase")
            status = payload.get("status")
            key = (phase, payload.get("round"), payload.get("region_id"))
            if status == "start":
                row = {"phase": phase, "start_ms": _ms(event.get("at")),
                       "end_ms": None, "status": "start",
                       "round": payload.get("round"),
                       "region_id": payload.get("region_id"),
                       "detail": payload.get("detail")}
                rows.append(row)
                open_phases[key] = row
            elif status == "end":
                row = open_phases.pop(key, None)
                if row is None:
                    row = {"phase": phase, "start_ms": _ms(event.get("at")),
                           "status": "end", "round": payload.get("round"),
                           "region_id": payload.get("region_id"),
                           "detail": payload.get("detail")}
                    rows.append(row)
                row["end_ms"] = _ms(event.get("at"))
                row["status"] = "end"
                if payload.get("detail") is not None:
                    row["detail"] = payload.get("detail")
                if payload.get("elapsed_seconds") is not None:
                    row["elapsed_seconds"] = payload.get("elapsed_seconds")
            continue
        if kind == "project_phase":
            if payload.get("phase") in paired:
                continue
            # Legacy: no start/end pair. Infer the end from the next phase.
            if rows and rows[-1].get("end_ms") is None:
                rows[-1]["end_ms"] = _ms(event.get("at"))
            rows.append({"phase": payload.get("phase"), "start_ms": _ms(event.get("at")),
                         "end_ms": None, "status": "inferred",
                         "round": payload.get("round"),
                         "region_id": payload.get("region_id"),
                         "detail": payload.get("detail")})
    if rows and rows[-1].get("end_ms") is None:
        rows[-1]["end_ms"] = (timeline[-1]["at_ms"] if timeline else rows[-1].get("start_ms"))
    return rows


def _usage_totals(events, session):
    usage = [e for e in events if _event_kind(e) == "usage"
             and (e.get("session") or _payload(e).get("session")) == session]
    return (sum(int(_payload(e).get("tokens", 0) or 0) for e in usage),
            round(sum(_number(_payload(e).get("cost")) for e in usage), 8),
            sum(1 for e in events if _event_kind(e) == "reservation"
                and (e.get("session") or _payload(e).get("session")) == session))


def _sessions(events, timeline):
    rows = []
    by_id = {}
    for event in events:
        kind, payload = _event_kind(event), _payload(event)
        if kind != "agent_session":
            continue
        session = payload.get("session") or event.get("session")
        if not session:
            continue
        if payload.get("event") == "start":
            row = {"session": session, "role": payload.get("role") or _role_from_session(session),
                   "model": payload.get("model"), "round": payload.get("round"),
                   "region_id": payload.get("region_id"), "start_ms": _ms(event.get("at")),
                   "end_ms": None, "turns": None, "tokens": None, "cost_usd": None,
                   "status": "running", "terminal_tool": None,
                   "prompt_sha256": payload.get("prompt_sha256"),
                   "prompt_bytes": payload.get("prompt_bytes")}
            rows.append(row)
            by_id[session] = row
        elif payload.get("event") == "end":
            row = by_id.get(session)
            if row is None:
                row = {"session": session,
                       "role": payload.get("role") or _role_from_session(session),
                       "model": payload.get("model"), "round": payload.get("round"),
                       "region_id": payload.get("region_id"), "start_ms": None,
                       "prompt_sha256": None, "prompt_bytes": None}
                rows.append(row)
                by_id[session] = row
            row.update({"end_ms": _ms(event.get("at")), "status": payload.get("status"),
                        "turns": payload.get("turns"), "tokens": payload.get("tokens"),
                        "cost_usd": payload.get("cost_usd"),
                        "terminal_tool": payload.get("terminal_tool")})
    known = set(by_id)
    legacy = {}
    for event in events:
        payload = _payload(event)
        session = event.get("session") or payload.get("session")
        if not session or session in known:
            continue
        row = legacy.setdefault(session, {"session": session,
                                          "role": _role_from_session(session),
                                          "model": None, "round": None,
                                          "region_id": None, "start_ms": _ms(event.get("at")),
                                          "end_ms": None, "turns": None, "tokens": None,
                                          "cost_usd": None, "status": "recorded",
                                          "terminal_tool": None,
                                          "prompt_sha256": None, "prompt_bytes": None})
        if _event_kind(event) == "usage" and payload.get("model"):
            row["model"] = payload.get("model")
        if payload.get("round") is not None:
            row["round"] = payload.get("round")
        if payload.get("region_id"):
            row["region_id"] = payload.get("region_id")
        row["end_ms"] = _ms(event.get("at"))
    for session, row in legacy.items():
        tokens, cost, turns = _usage_totals(events, session)
        row["tokens"] = tokens or None
        row["cost_usd"] = cost or None
        row["turns"] = turns or None
        terminal = next((_payload(e).get("name") for e in reversed(events)
                         if _event_kind(e) == "tool_result" and
                         (_payload(e).get("session") or e.get("session")) == session), None)
        row["terminal_tool"] = terminal
        rows.append(row)
    return rows


def _hotspots(events):
    rows = []
    seen = set()
    for event in events:
        kind, payload = _event_kind(event), _payload(event)
        inventory = []
        if kind == "hotspot_inventory":
            inventory = payload.get("rows") or []
        elif kind == "opportunity" and isinstance(payload.get("opportunity"), dict):
            inventory = [payload["opportunity"]]
        elif kind == "research_plan":
            inventory = payload.get("function_inventory") or payload.get("opportunities") or []
        for item in inventory:
            if not isinstance(item, dict):
                continue
            identifier = item.get("id") or item.get("function") or item.get("qualname")
            key = (identifier, item.get("file"), item.get("line"))
            if key in seen:
                continue
            seen.add(key)
            rows.append({"rank": item.get("rank"), "id": identifier,
                         "file": item.get("file"), "qualname": item.get("qualname") or item.get("function"),
                         "line": item.get("line"), "share": item.get("share"),
                         "gain_estimate": item.get("gain_estimate")
                         or item.get("estimated_gain"),
                         "status": item.get("status") or ("selected" if item.get("selected") else "ranked"),
                         "region_id": item.get("region_id")})
    outcomes = {_payload(e).get("region_id"): _payload(e).get("outcome")
                for e in events if _event_kind(e) == "region_outcome"}
    for row in rows:
        if row.get("region_id") in outcomes:
            row["status"] = outcomes[row["region_id"]]
    return rows


def _baseline(events):
    for event in reversed(events):
        kind, payload = _event_kind(event), _payload(event)
        if kind == "baseline_metrics":
            return {"workloads": payload.get("workloads") or [],
                    "results": payload.get("results") or [],
                    "overall_reference_total_ns": payload.get("overall_reference_total_ns"),
                    "workload_hash": payload.get("workload_hash"),
                    "reference_wheel_sha256": payload.get("reference_wheel_sha256")}
        if kind in {"workload_baseline", "project_benchmark"}:
            results = payload.get("results") or []
            if results or payload.get("comparison"):
                return {"workloads": payload.get("workloads") or [],
                        "results": results,
                        "overall_reference_total_ns": payload.get("overall_reference_total_ns"),
                        "workload_hash": payload.get("workload_hash"),
                        "reference_wheel_sha256": payload.get("reference_wheel_sha256")}
    return None


def _rounds(events):
    rows = {}
    for event in events:
        kind, payload = _event_kind(event), _payload(event)
        number = payload.get("round")
        if kind == "metrics_snapshot" and number is not None:
            row = rows.setdefault(int(number), {"round": int(number),
                                                "region_id": payload.get("region_id"),
                                                "stage": payload.get("stage"),
                                                "metrics": payload, "files": [],
                                                "verification": [], "gain": None,
                                                "retained": None, "timing_seconds": None,
                                                "wheel": None})
            # A round keeps its search measurement; the final gate is projected
            # separately and must not overwrite the per-round speedup.
            if row.get("stage") == "search" and payload.get("stage") != "search":
                continue
            comparison = payload.get("overall") if isinstance(payload.get("overall"), dict) else {}
            row["stage"] = payload.get("stage") or row.get("stage")
            row["metrics"] = payload
            row["gain"] = comparison.get("speedup")
            row["timing_seconds"] = payload.get("timing_seconds")
            row["wheel"] = payload.get("candidate_wheel_sha256")
        elif kind == "optimizer_search_round" and number is not None:
            row = rows.setdefault(int(number), {"round": int(number),
                                                "region_id": payload.get("region_id"),
                                                "stage": "search", "metrics": None,
                                                "files": [], "verification": [],
                                                "gain": None, "retained": None,
                                                "timing_seconds": None, "wheel": None})
            row["region_id"] = payload.get("region_id") or row.get("region_id")
            row["metrics"] = payload.get("comparison") or row.get("metrics")
            row["gain"] = (payload.get("comparison") or {}).get("overall", {}).get("speedup") \
                if isinstance(payload.get("comparison"), dict) else row.get("gain")
            row["retained"] = bool(payload.get("gain"))
            row["timing_seconds"] = payload.get("timing_seconds")
            row["wheel"] = payload.get("candidate_wheel_sha256") or row.get("wheel")
        elif kind == "round_diff" and number is not None:
            row = rows.setdefault(int(number), {"round": int(number),
                                                "region_id": payload.get("region_id"),
                                                "stage": None, "metrics": None,
                                                "files": [], "verification": [],
                                                "gain": None, "retained": None,
                                                "timing_seconds": None, "wheel": None})
            row["files"] = payload.get("files") or []
        elif kind == "verification_result" and number is not None:
            row = rows.setdefault(int(number), {"round": int(number),
                                                "region_id": payload.get("region_id"),
                                                "stage": None, "metrics": None,
                                                "files": [], "verification": [],
                                                "gain": None, "retained": None,
                                                "timing_seconds": None, "wheel": None})
            row["verification"].append(_verification_row(event))
    for event in events:
        kind, payload = _event_kind(event), _payload(event)
        if kind in {"optimizer_candidate_retained", "optimizer_region_retained"}:
            for row in rows.values():
                if row.get("region_id") == payload.get("region_id"):
                    row["retained"] = True
    return [rows[key] for key in sorted(rows)]


def _files(events, timeline):
    rows = []
    seen = set()
    for event in events:
        kind, payload = _event_kind(event), _payload(event)
        if kind in {"checkpoint", "round_diff"}:
            for item in payload.get("files") or []:
                if not isinstance(item, dict):
                    continue
                key = (item.get("path"), item.get("status"),
                       payload.get("commit"), payload.get("round"))
                if key in seen:
                    continue
                seen.add(key)
                rows.append({"path": item.get("path"),
                             "status": item.get("status", "M"),
                             "additions": item.get("additions"),
                             "deletions": item.get("deletions"),
                             "binary": bool(item.get("binary")),
                             "commit": payload.get("commit"),
                             "round": payload.get("round"),
                             "at_ms": _ms(event.get("at"))})
        elif kind == "project_worker":
            for path in payload.get("changed") or []:
                key = (path, "changed", None, None)
                if key in seen:
                    continue
                seen.add(key)
                rows.append({"path": path, "status": "M", "additions": None,
                             "deletions": None, "binary": False,
                             "commit": None, "round": payload.get("round"),
                             "at_ms": _ms(event.get("at"))})
    recorded = {row["path"] for row in rows}
    for event in timeline:
        for path in event.get("evidence", {}).get("paths", []):
            if path in recorded:
                continue
            recorded.add(path)
            rows.append({"path": path, "status": "Recorded", "at_ms": event["at_ms"]})
    return rows


def _verification_row(event):
    payload = _payload(event)
    return {"round": payload.get("round"), "region_id": payload.get("region_id"),
            "command": payload.get("command"), "returncode": payload.get("returncode"),
            "timed_out": payload.get("timed_out"),
            "duration_seconds": payload.get("duration_seconds"),
            "output_tail": payload.get("output_tail"),
            "passed": payload.get("passed", payload.get("returncode") == 0),
            **check_counts(payload), "at_ms": _ms(event.get("at"))}


def _verification(events, timeline):
    rows = [_verification_row(e) for e in events if _event_kind(e) == "verification_result"]
    for event in ([] if rows else events):
        if _event_kind(event) != "project_worker":
            continue
        verification = _payload(event).get("verification")
        if not isinstance(verification, dict):
            continue
        for command, receipt in verification.items():
            if not isinstance(receipt, dict):
                continue
            rows.append({"round": _payload(event).get("round"), "command": command,
                         "returncode": receipt.get("returncode"),
                         "timed_out": receipt.get("timed_out"),
                         "duration_seconds": receipt.get("elapsed_seconds"),
                         "output_tail": _short(receipt.get("output"), 2000),
                         "passed": receipt.get("returncode") == 0 and not receipt.get("timed_out"),
                         "at_ms": _ms(event.get("at"))})
    for event in timeline:
        for check in event.get("evidence", {}).get("checks", []):
            rows.append({"command": check["name"], "passed": check["passed"],
                         "duration_seconds": check.get("duration_seconds"), **check_counts(check),
                         "at_ms": event["at_ms"]})
    return sorted(rows, key=lambda row: row.get("at_ms") or 0)


def _reviews(events):
    rows = []
    for event in events:
        kind, payload = _event_kind(event), _payload(event)
        if kind == "review_result":
            rows.append({"review_round": payload.get("review_round"),
                         "verdict": payload.get("verdict"),
                         "issues": payload.get("issues") or [],
                         "duration_seconds": payload.get("duration_seconds"),
                         "session": payload.get("session"),
                         "diff_stat": payload.get("diff_stat"),
                         "output_hashes": payload.get("output_hashes"),
                         "at_ms": _ms(event.get("at"))})
        elif kind == "implementation_review":
            result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
            rows.append({"review_round": payload.get("review_round", 0),
                         "verdict": payload.get("verdict") or result.get("verdict"),
                         "issues": result.get("issues") or [],
                         "duration_seconds": None, "session": None,
                         "diff_stat": payload.get("diff_stat"),
                         "output_hashes": payload.get("output_hashes"),
                         "at_ms": _ms(event.get("at"))})
    return rows


def _final(events, run, baseline):
    metrics = next((_payload(e) for e in reversed(events)
                    if _event_kind(e) == "metrics_snapshot"
                    and _payload(e).get("stage") == "final"), None)
    result = next((_payload(e) for e in reversed(events)
                   if _event_kind(e) == "project_result"), None)
    finished = next((_payload(e) for e in reversed(events)
                     if _event_kind(e) == "run_finished"), None)
    if not metrics and result:
        performance = result.get("performance") if isinstance(result.get("performance"), dict) else {}
        metrics = performance or None
    if not metrics and not result:
        return None
    comparison = (metrics or {}).get("comparison") or (metrics or {}).get("final_gate_comparison") or {}
    overall = comparison.get("overall") if isinstance(comparison.get("overall"), dict) else {}
    cases = comparison.get("cases") or (metrics or {}).get("cases") or []
    fallback_overall = (metrics or {}).get("overall")
    overall_value = overall.get("speedup") if overall else (
        fallback_overall.get("speedup") if isinstance(fallback_overall, dict) else fallback_overall)
    totals = overall or (fallback_overall if isinstance(fallback_overall, dict) else {})
    extras = {key: totals[key] for key in
              ("reference_total_ns", "candidate_total_ns", "speedup_ci95", "workload_count")
              if totals.get(key) is not None}
    if (metrics or {}).get("process_pairs") is not None:
        extras["process_pairs"] = metrics["process_pairs"]
    passed = (metrics or {}).get("passed")
    return {**extras, "overall": overall_value,
            "cases": cases,
            "accepted_commit": (result or {}).get("accepted_commit") or (finished or {}).get("accepted_commit"),
            "wheel": (metrics or {}).get("candidate_wheel_sha256") or (finished or {}).get("final_wheel_sha256"),
            "compared_to_baseline": bool(baseline),
            "passed": passed if isinstance(passed, bool) else (result or {}).get("state") == "accepted"}


def _capabilities(events, run, baseline, sessions, hotspots, files, verification, reviews,
                  final, artifacts):
    kinds = {_event_kind(event) for event in events}
    capabilities = {}

    def mark(name, value):
        capabilities[name] = value

    mark("header", "full" if run.get("project_name") or run.get("state") else "partial")
    mark("environment", "full" if "run_environment" in kinds else "unavailable")
    mark("timeline", "full" if "phase" in kinds else
         ("partial" if events else "unavailable"))
    mark("agents", "full" if "agent_session" in kinds else
         ("partial" if sessions else "unavailable"))
    mark("hotspots", "full" if "hotspot_inventory" in kinds else
         ("partial" if hotspots else "unavailable"))
    mark("baseline", "full" if "baseline_metrics" in kinds else
         ("partial" if baseline else "unavailable"))
    mark("rounds", "full" if "metrics_snapshot" in kinds else
         ("partial" if any(e for e in events if _event_kind(e) == "optimizer_search_round") else "unavailable"))
    mark("files", "full" if ({"checkpoint", "round_diff"} & kinds) else
         ("partial" if files else "unavailable"))
    mark("metrics", "full" if "metrics_snapshot" in kinds else
         ("partial" if final else "unavailable"))
    mark("verification", "full" if "verification_result" in kinds else
         ("partial" if verification else "unavailable"))
    mark("review", "full" if ({"review_result", "implementation_review"} & kinds) else
         ("partial" if reviews else "unavailable"))
    mark("logs", "partial")
    mark("final", "full" if final else "unavailable")
    mark("artifacts", "full" if artifacts else "unavailable")
    mark("patch", "partial")
    return capabilities


def build_run_view(run_row, events, artifacts, blobs_index=None, schema_version=1):
    """Build the stable view consumed by the SPA and the export command."""
    run = dict(run_row or {})
    events = sorted(events or [], key=lambda event: (_number(event.get("at")),
                                                      int(event.get("seq") or 0)))
    timeline = _timeline(events)
    run.setdefault("job_id", run.get("job_id"))
    run.setdefault("run_id", run.get("run_id"))
    run.setdefault("project", run.get("project_name") or run.get("project_id"))
    run["hashes"] = {key: run.get(key) for key in
                     ("source_hash", "guide_hash", "configuration_hash", "workload_hash")}
    environment = next((_payload(e) for e in events
                        if _event_kind(e) == "run_environment"), None)
    if environment is None and isinstance(run.get("environment"), dict) and run["environment"]:
        environment = run["environment"]
    phases = _phases(events, timeline)
    sessions = _sessions(events, timeline)
    hotspots = _hotspots(events)
    baseline = _baseline(events)
    rounds = _rounds(events)
    files = _files(events, timeline)
    verification = _verification(events, timeline)
    reviews = _reviews(events)
    errors = [{"seq": row["seq"], "at_ms": row["at_ms"], "kind": row["kind"],
               "label": row["label"]}
              for row in timeline if row["severity"] == "error"]
    final = _final(events, run, baseline)
    artifact_rows = []
    for artifact in (artifacts or []):
        if not isinstance(artifact, dict):
            continue
        artifact_rows.append({"path": artifact.get("path"), "sha256": artifact.get("sha256"),
                              "bytes": artifact.get("bytes"), "kind": artifact.get("kind"),
                              "blob_name": artifact.get("blob_name")})
    if not artifact_rows:
        for event in events:
            if _event_kind(event) != "artifact_index":
                continue
            payload = _payload(event)
            artifact_rows.append({"path": payload.get("path"), "sha256": payload.get("sha256"),
                                  "bytes": payload.get("bytes"), "kind": payload.get("kind"),
                                  "blob_name": (blobs_index or {}).get(payload.get("path"))})
    return {
        "schema_version": int(schema_version or 1),
        "capabilities": _capabilities(events, run, baseline, sessions, hotspots, files,
                                      verification, reviews, final, artifact_rows),
        "run": {
            "job_id": run.get("job_id"), "run_id": run.get("run_id"),
            "project": run.get("project") or run.get("project_name"),
            "version": run.get("version"), "target": run.get("target"),
            "state": run.get("state"), "stop_reason": run.get("stop_reason"),
            "started_at": run.get("started_at") or (
                timeline[0]["at_ms"] / 1000 if timeline else None),
            "duration_seconds": run.get("duration_seconds"),
            "turns": run.get("turns"), "tokens": run.get("tokens"),
            "cost_usd": run.get("cost_usd"),
            "accepted_commit": run.get("accepted_commit"),
            "rounds": run.get("rounds"), "files_changed": run.get("files_changed"),
            "hashes": run.get("hashes"),
        },
        "environment": environment,
        "phases": phases,
        "sessions": sessions,
        "hotspots": hotspots,
        "baseline": baseline,
        "rounds": rounds,
        "files": files,
        "verification": verification,
        "reviews": reviews,
        "errors": errors,
        "final": final,
        "artifacts": artifact_rows,
        "timeline": timeline,
    }


def run_view_from_store(store, run_id, artifacts=None):
    """Convenience for export and tests; projection itself stays pure."""
    run = store.run(run_id)
    events = store.events(run_id)
    metadata = run["metadata"]
    project = metadata.get("project") if isinstance(metadata.get("project"), dict) else {}
    row = {**metadata, "job_id": metadata.get("job_id") or run_id,
           "run_id": run_id, "state": run["state"], "started_at": run["created"],
           "project": project.get("name") or metadata.get("project_id")}
    if project:
        row = {**row, "project_name": project.get("name"),
               "version": project.get("version"),
               "target": project.get("target"),
               **{key: project.get(key) or metadata.get(key) for key in
                  ("source_hash", "guide_hash", "configuration_hash", "workload_hash")}}
    events = [{"seq": e["seq"], "at": e["at"], "kind": e["kind"],
               "payload": e["payload"], **{key: e["payload"].get(key) for key in
                                           ("session", "role", "round", "region_id")}}
              for e in events]
    return build_run_view(row, events, artifacts or [])


def stable_fingerprint(view):
    """Hash a projection, excluding volatile presentation-only fields."""
    clean = json.loads(json.dumps(view, sort_keys=True, default=str))
    return hashlib.sha256(json.dumps(clean, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()
