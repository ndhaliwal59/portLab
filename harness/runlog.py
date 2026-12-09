"""Structured run-event helpers shared by emitters, uploader, and RunView.

Nothing in this module touches Postgres or the network. It only bounds, redacts,
and projects event payloads so the same rules apply while a run is live and when
it is uploaded later.
"""
from __future__ import annotations

import builtins
import hashlib
import json
import time
from pathlib import Path, PurePosixPath

from .runtime import redact_bytes

# Event size tiers. These are upload rules, not model-visible limits.
SMALL_EVENT_LIMIT = 64 * 1024
MEDIUM_EVENT_LIMIT = 256 * 1024
BLOB_LIMIT = 8 * 1024 * 1024
JOB_BLOB_BUDGET = 50 * 1024 * 1024
EVENTS_WARN_BYTES = 5 * 1024 * 1024
EVENTS_COMPACT_BYTES = 20 * 1024 * 1024

SMALL_KINDS = frozenset({
    "run_environment", "phase", "heartbeat", "agent_session", "tool_started",
    "checkpoint", "round_diff", "hotspot_inventory", "baseline_metrics",
    "metrics_snapshot", "verification_result", "review_result", "region_outcome",
    "run_finished", "artifact_index", "created", "state", "agent_end",
    "reservation", "usage", "api_timing", "response", "retry", "api_error",
    "api_pause", "budget_pause", "response_limit", "project_phase",
    "optimizer_region_attempt", "optimizer_search_round", "optimizer_candidate_retained",
    "optimizer_region_retained", "optimizer_round_failure",
    "optimizer_verification_failure", "optimizer_region_writer_blocked",
    "implementation_review", "implementation_review_fix",
    "implementation_review_fix_failure", "project_worker", "project_result",
    "writer_native_boundary", "writer_prompt_compaction", "tool_timing",
    "abandoned_request",
})

MEDIUM_KINDS = frozenset({
    "project_benchmark", "research_plan", "opportunity", "workload_baseline",
    "discovery_packet_outcome",
})

BODY_KINDS = frozenset({"message", "tool_result"})

# Event kinds whose losses can hide a wrong terminal decision.
CORRECTNESS_KINDS = frozenset({
    "phase", "run_finished", "metrics_snapshot", "baseline_metrics",
    "verification_result", "review_result", "region_outcome",
})


def redacted_json(value) -> str:
    """Serialize JSON with credentials removed before it can be persisted."""
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return redact_bytes(text.encode("utf-8")).decode("utf-8", errors="replace")


def redacted_value(value):
    """Return a JSON-compatible value with credentials removed."""
    try:
        return json.loads(redacted_json(value))
    except (ValueError, TypeError):
        # A credential may have contained JSON syntax. Keep a bounded marker
        # rather than ever storing the unredacted bytes.
        text = redacted_json(value)
        return {"redacted": True, "sha256": hashlib.sha256(text.encode()).hexdigest(),
                "bytes": len(text.encode())}


def payload_bytes(value) -> int:
    return len(redacted_json(value).encode("utf-8"))


def _clip_string(value: str, limit: int) -> str:
    raw = value.encode("utf-8")
    if len(raw) <= limit:
        return value
    head = raw[: max(0, limit - 40)].decode("utf-8", errors="ignore")
    return head + f"...[{len(raw) - len(head.encode())} bytes omitted]"


def compact_value(value, *, string_limit=2048, list_limit=100, depth=0):
    """Recursively bound a JSON value without ever returning invalid JSON."""
    if depth > 8:
        return "[depth omitted]"
    if isinstance(value, str):
        return _clip_string(value, string_limit)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, list):
        rows = [compact_value(item, string_limit=string_limit,
                              list_limit=list_limit, depth=depth + 1)
                for item in value[:list_limit]]
        if len(value) > list_limit:
            rows.append(f"[{len(value) - list_limit} more items omitted]")
        return rows
    if isinstance(value, dict):
        rows = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= 200:
                rows["_omitted_keys"] = len(value) - 200
                break
            rows[str(key)] = compact_value(item, string_limit=string_limit,
                                           list_limit=list_limit, depth=depth + 1)
        return rows
    return _clip_string(str(value), string_limit)


def compact_payload(value, limit: int) -> tuple[dict, bool]:
    """Return a payload that fits ``limit`` bytes and whether it was compacted."""
    value = redacted_value(value)
    if not isinstance(value, dict):
        value = {"value": value}
    if payload_bytes(value) <= limit:
        return value, False
    compact = compact_value(value, string_limit=512, list_limit=25)
    if payload_bytes(compact) <= limit:
        return compact, True
    # Last resort: a valid summary that still names the original document.
    digest = hashlib.sha256(redacted_json(value).encode()).hexdigest()
    summary = {"compact": True, "sha256": digest,
               "original_bytes": payload_bytes(value),
               "keys": sorted(value)[:50]}
    if payload_bytes(summary) > limit:
        summary["keys"] = summary["keys"][:10]
    return summary, True


def tool_replay_facts(payload):
    """Keep bounded receipt metadata for edits and installed-wheel tests."""
    name = payload.get("name") or payload.get("tool_name")
    receipt = payload.get("receipt")
    if isinstance(receipt, dict):
        if receipt.get("is_error") is not False:
            return {}
        value = receipt.get("value")
    else:
        if payload.get("is_error") is not False:
            return {}
        value = payload.get("replay")
    if not isinstance(value, dict):
        return {}
    if name in {"write_file", "patch_file"} and value.get("changed") is True:
        path = value.get("path")
        if (isinstance(path, str) and 0 < len(path) <= 240 and path.isprintable()
                and not PurePosixPath(path).is_absolute() and ".." not in PurePosixPath(path).parts):
            facts = {"path": path, "changed": True}
            replacements = value.get("replacements")
            if type(replacements) is int and replacements > 0:
                facts["replacements"] = replacements
            return facts
    if name == "run_cmd" and type(value.get("executed")) is int and value["executed"] >= 0:
        if isinstance(value.get("passed"), bool):
            return {"passed": value["passed"], **check_counts(value)}
    return {}


def check_counts(receipt):
    return {key: receipt[key] for key in ("count", "executed", "replayed")
            if type(receipt.get(key)) is int and receipt[key] >= 0}


def body_stub(kind: str, payload: dict) -> dict:
    """T2 shape: never persist a message or tool-result body."""
    value = payload if isinstance(payload, dict) else {}
    content = value.get("content")
    message = value.get("message") if isinstance(value.get("message"), dict) else {}
    text = ""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "".join(str(block.get("text", "")) for block in content
                       if isinstance(block, dict))
    elif isinstance(message.get("content"), str):
        text = message["content"]
    elif isinstance(message.get("content"), list):
        text = "".join(str(block.get("text", "")) for block in message["content"]
                       if isinstance(block, dict))
    encoded = redact_bytes(text.encode()) if text else b""
    receipt = value.get("receipt") if isinstance(value.get("receipt"), dict) else {}
    facts = tool_replay_facts(value) if kind == "tool_result" else {}
    return {
        **({"replay": facts} if facts else {}),
        "session": value.get("session") or message.get("session"),
        "role": value.get("role") or message.get("role"),
        "message_role": message.get("role") or value.get("message_role"),
        "content_types": value.get("content_types") or [
            block.get("type") for block in value.get("content", []) if isinstance(block, dict)],
        "bytes": len(encoded),
        "sha256": hashlib.sha256(encoded).hexdigest() if encoded else None,
        "tool_name": value.get("name") or value.get("tool_name"),
        "tool_use_id": value.get("id") or value.get("tool_use_id"),
        "is_error": receipt.get("is_error", value.get("is_error")),
        "path": value.get("path"),
        "blob_name": None,
        "kind": kind,
    }


def tiered_event(kind: str, payload, *, seq=None, at=None, session=None,
                 role=None, round=None, region_id=None) -> dict:
    """Apply the spec's T0/T1/T2 rules and return an upload-ready event."""
    if kind in BODY_KINDS:
        small = body_stub(kind, payload)
        return {"seq": seq, "at": at, "kind": kind, "session": session or small.get("session"),
                "role": role or small.get("role"), "round": round,
                "region_id": region_id, "payload": redacted_value(small),
                "payload_ref": None}
    limit = MEDIUM_EVENT_LIMIT if kind in MEDIUM_KINDS else SMALL_EVENT_LIMIT
    bounded, compacted = compact_payload(payload, limit)
    bounded["_compacted"] = True if compacted else bounded.get("_compacted", False)
    return {"seq": seq, "at": at, "kind": kind, "session": session,
            "role": role, "round": round, "region_id": region_id,
            "payload": bounded, "payload_ref": None,
            "payload_bytes": payload_bytes(bounded)}


def environment_payload(spec, config, *, job_id=None, region=None, size=None,
                        image=None, toolchain=None, workload=None, git_base=None):
    limits = config.get("limits", {}) if isinstance(config, dict) else {}
    models = config.get("models", {}) if isinstance(config, dict) else {}
    pricing = config.get("pricing", {}) if isinstance(config, dict) else {}
    metadata = spec.metadata() if hasattr(spec, "metadata") else {}
    return redacted_value({
        "job_id": job_id,
        "run_id": metadata.get("id"),
        "region": region,
        "size": size,
        "image": image,
        "python": metadata.get("python"),
        "toolchain": toolchain,
        "models": models,
        "limits": limits,
        "pricing": pricing,
        "workload": workload,
        "git": {"base": git_base, "source_hash": metadata.get("source_hash"),
                "configuration_hash": metadata.get("configuration_hash")},
        "project": {"id": metadata.get("id"), "name": metadata.get("name"),
                    "version": metadata.get("version"), "target": metadata.get("target")},
    })


def run_finished_payload(store, run_id, state, payload) -> dict:
    events = store.events(run_id)
    usage = [e["payload"] for e in events if e["kind"] == "usage"]
    reservations = [e["payload"] for e in events if e["kind"] == "reservation"]
    accepted = next((e["payload"] for e in reversed(events)
                     if e["kind"] == "project_result" and e["payload"].get("accepted_commit")), None)
    metrics = next((e["payload"] for e in reversed(events)
                    if e["kind"] == "metrics_snapshot" and e["payload"].get("stage") == "final"), None)
    rounds = len([e for e in events if e["kind"] in {"optimizer_search_round", "metrics_snapshot"}])
    files = set()
    for event in events:
        if event["kind"] == "round_diff":
            files.update(row.get("path") for row in event["payload"].get("files", [])
                         if isinstance(row, dict))
    record = store.run(run_id)
    created = float(record.get("created") or time.time())
    ended = float(events[-1]["at"]) if events else created
    wheel = ((metrics or {}).get("candidate_wheel_sha256") or
             (accepted or {}).get("performance", {}).get("candidate_wheel_sha256") or
             payload.get("best_wheel_sha256"))
    return redacted_value({
        "state": state,
        "stop_reason": payload.get("stop_reason") or payload.get("reason"),
        "duration_seconds": max(0.0, ended - created),
        "turns": len(reservations),
        "tokens": sum(int(row.get("tokens", 0) or 0) for row in usage),
        "cost_usd": round(sum(float(row.get("cost", 0) or 0) for row in usage), 8),
        "accepted_commit": (accepted or {}).get("accepted_commit") or payload.get("accepted_commit"),
        "final_wheel_sha256": wheel,
        "counts": {"rounds": rounds, "regions": len(payload.get("completed_regions") or {}),
                   "files": len(files)},
        "blockers": payload.get("blockers") or [],
        "project_id": record.get("metadata", {}).get("project_id"),
    })


def phase_event(store, run_id, phase, status, *, round=None, region_id=None,
                elapsed_seconds=None, detail=None, **extra):
    payload = {"phase": phase, "status": status, "round": round,
               "region_id": region_id,
               "elapsed_seconds": builtins.round(float(elapsed_seconds or 0), 3),
               "detail": detail}
    payload.update(extra)
    store.event(run_id, "phase", payload)
    return payload


def close_open_phase(store, run_id, *, phase=None):
    """Close the last unmatched phase start so gaps are visible in playback."""
    opened = None
    for event in store.events(run_id):
        if event["kind"] != "phase":
            continue
        payload = event["payload"]
        if payload.get("status") == "start":
            if phase is None or payload.get("phase") == phase:
                opened = event
        elif payload.get("status") == "end" and opened is not None:
            if payload.get("phase") == opened["payload"].get("phase"):
                opened = None
    if opened is not None:
        phase_event(store, run_id, opened["payload"].get("phase"), "end",
                    round=opened["payload"].get("round"),
                    region_id=opened["payload"].get("region_id"),
                    elapsed_seconds=max(0.0, time.time() - float(opened["at"])))


def phase_start(store, run_id, phase, **evidence):
    close_open_phase(store, run_id)
    detail = evidence.pop("detail", None)
    extra = {key: value for key, value in evidence.items()
             if key not in {"round", "region_id"}}
    phase_event(store, run_id, phase, "start", round=evidence.get("round"),
                region_id=evidence.get("region_id"),
                detail=detail or (json.dumps(extra, sort_keys=True, default=str)[:500]
                                  if extra else None), **extra)


def phase_end(store, run_id, phase, *, round=None, region_id=None, **evidence):
    phase_event(store, run_id, phase, "end", round=round, region_id=region_id,
                elapsed_seconds=evidence.pop("elapsed_seconds", None),
                detail=evidence.pop("detail", None),
                **{key: value for key, value in evidence.items()
                   if key not in {"round", "region_id"}})


def metrics_snapshot(store, run_id, report, stage, round_number, region_id):
    if not isinstance(report, dict):
        return
    comparison = report.get("comparison") or report.get("final_gate_comparison") or {}
    overall = comparison.get("overall") if isinstance(comparison, dict) else {}
    cases = comparison.get("cases", []) if isinstance(comparison, dict) else []
    payload = {
        "stage": stage, "round": round_number, "region_id": region_id,
        "candidate_wheel_sha256": report.get("candidate_wheel_sha256"),
        "reference_wheel_sha256": report.get("reference_wheel_sha256"),
        "process_pairs": report.get("process_pairs"),
        "timing_seconds": report.get("timing_seconds"),
        "passed": report.get("passed"),
        "overall": overall if isinstance(overall, dict) else {},
        "cases": cases if isinstance(cases, list) else [],
    }
    payload["snapshot_key"] = hashlib.sha256(json.dumps(
        {key: payload[key] for key in ("stage", "round", "region_id",
                                      "candidate_wheel_sha256", "passed")},
        sort_keys=True, default=str).encode()).hexdigest()
    store.event_once(run_id, "metrics_snapshot", "snapshot_key", payload)


def _workload_summary(workload):
    """Name the bounded workload set without copying its arguments."""
    if not isinstance(workload, dict):
        return workload
    summary = {"path": workload.get("path"), "hash": workload.get("hash")}
    path = workload.get("path")
    if isinstance(path, str) and path and not path.startswith("http"):
        try:
            document = json.loads(Path(path).read_text())
        except (OSError, ValueError, UnicodeDecodeError):
            document = {}
        rows = document.get("workloads") if isinstance(document, dict) else None
        if isinstance(rows, list):
            summary["count"] = len(rows)
            summary["ids"] = [row.get("id") for row in rows
                              if isinstance(row, dict) and row.get("id")][:200]
    summary.setdefault("count", 0)
    summary.setdefault("ids", [])
    return summary


def seed_run_environment(store, run_id, spec, config, **kwargs):
    try:
        if "workload" in kwargs:
            kwargs["workload"] = _workload_summary(kwargs["workload"])
        payload = environment_payload(spec, config, **kwargs)
        return store.event_once(run_id, "run_environment", "run_id", payload)
    except Exception:
        # Environment metadata is diagnostic; a malformed config must not stop
        # the run before the first correctness event is written.
        return False
