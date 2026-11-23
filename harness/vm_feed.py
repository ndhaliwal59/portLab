"""Human-readable VM log feed lines; raw evidence belongs in vm-detail.log."""
from __future__ import annotations

import json
import time
from pathlib import PurePosixPath


def feed_stamp(at) -> str:
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(at)))
    except (TypeError, ValueError, OverflowError, OSError):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _clip(text, limit=96) -> str:
    value = " ".join(str(text).split())
    if len(value) <= limit:
        return value
    return value[: limit - 3] + "..."


def _basename(path) -> str:
    if not path:
        return ""
    return PurePosixPath(str(path).replace("\\", "/")).name


def _short_hash(value) -> str:
    text = str(value or "")
    if len(text) <= 12:
        return text
    return text[:12]


def _kv_pairs(payload: dict, *, skip=()) -> str:
    parts = []
    for key in sorted(payload):
        if key in skip:
            continue
        value = payload[key]
        if value is None or value == "" or value == {} or value == []:
            continue
        if isinstance(value, (dict, list)):
            encoded = json.dumps(value, sort_keys=True, separators=(",", ":"))
            parts.append(f"{key}={_clip(encoded, 48)}")
        else:
            parts.append(f"{key}={_clip(value, 48)}")
    return " ".join(parts[:6])


def _tool_summary(name: str, receipt: dict) -> str:
    value = receipt.get("value")
    if name == "run_cmd" and isinstance(value, dict):
        bits = [str(value.get("command_id") or "")]
        if value.get("selector"):
            bits.append(str(value["selector"]))
        if value.get("status"):
            bits.append(str(value["status"]))
        return _clip(" ".join(bit for bit in bits if bit))
    if name in {"read_file", "write_file", "patch_file", "commit_file"}:
        if isinstance(value, dict):
            return _basename(value.get("path") or value.get("file") or "")
        if isinstance(value, str):
            return _basename(value)
    if name in {"submit_result", "submit_review", "submit_plan"} and isinstance(value, dict):
        for key in ("verdict", "status", "stop_reason"):
            if value.get(key):
                return str(value[key])
        if value.get("summary"):
            return _clip(value["summary"])
    if isinstance(value, dict) and value.get("error"):
        return str(value["error"])
    if isinstance(value, str) and value:
        return _clip(value)
    return ""


def _subphase_line(kind: str, payload: dict) -> str | None:
    if kind == "research_plan_revision":
        return f"subphase research_plan revision={payload.get('revision', '?')}"
    if kind == "research_workload_revision":
        return "subphase research_workload"
    if kind == "research_review_attempt":
        return "subphase research_review attempt"
    if kind == "research_review":
        result = payload.get("result")
        verdict = payload.get("verdict")
        if verdict is None and isinstance(result, dict):
            verdict = result.get("verdict")
        return f"subphase research_review verdict={verdict or '?'}"
    if kind == "research_plan_validation_revision":
        return "subphase research_plan_validation"
    if kind == "optimizer_region_attempt":
        return f"subphase optimizer region={payload.get('region_id', '?')}"
    if kind == "optimizer_search_round":
        bits = []
        if payload.get("round") is not None:
            bits.append(f"round={payload['round']}")
        if payload.get("region_id"):
            bits.append(f"region={payload['region_id']}")
        return "subphase optimizer_search " + " ".join(bits)
    if kind == "optimizer_candidate_retained":
        return f"subphase optimizer_candidate region={payload.get('region_id', '?')}"
    if kind == "optimizer_region_retained":
        return f"subphase optimizer_region_retained region={payload.get('region_id', '?')}"
    if kind in {"optimizer_round_failure", "optimizer_verification_failure"}:
        return f"subphase {kind.replace('_', ' ')} round={payload.get('round', '?')}"
    if kind == "implementation_review":
        result = payload.get("result") or {}
        verdict = result.get("verdict") if isinstance(result, dict) else None
        return f"subphase implementation_review verdict={verdict or '?'}"
    if kind == "implementation_review_fix":
        return "subphase implementation_review_fix"
    if kind == "project_worker":
        task = _basename(payload.get("task") or "")
        base = _clip(payload.get("base") or "")
        return f"subphase project_worker task={task or '?'} base={base or '?'}"
    if kind == "project_result":
        status = payload.get("status") or payload.get("state") or "?"
        line = f"subphase project_result status={status}"
        if payload.get("operation"):
            line += f" operation={payload['operation']}"
        if payload.get("termination_class"):
            line += f" termination={payload['termination_class']}"
        return line
    if kind == "opportunity":
        opp = payload.get("opportunity") or {}
        label = opp.get("id") or opp.get("function") or "?"
        return f"subphase opportunity {label}"
    if kind == "workload_baseline":
        return f"subphase workload_baseline hash={_short_hash(payload.get('workload_hash'))}"
    if kind == "project_benchmark":
        passed = payload.get("passed")
        return f"subphase project_benchmark passed={passed}"
    return None


def format_feed_line(event: dict) -> str | None:
    kind = event.get("kind")
    payload = event.get("payload")
    if not isinstance(payload, dict):
        payload = {}

    if kind == "project_phase":
        phase = payload.get("phase", "?")
        extras = dict(payload)
        if extras.get("task"):
            extras["task"] = _basename(extras["task"])
        evidence = _kv_pairs(extras, skip={"phase"})
        line = f"phase {phase}"
        if evidence:
            line += f" {evidence}"
        return line

    if kind == "state":
        return f"state {payload.get('state', '?')}"

    if kind == "created":
        project = payload.get("project_id") or payload.get("id") or "run"
        return f"main {project} started"

    if kind == "tool_result":
        name = payload.get("name", "?")
        receipt = payload.get("receipt") if isinstance(payload.get("receipt"), dict) else {}
        summary = _tool_summary(name, receipt)
        flag = " error" if receipt.get("is_error") else ""
        line = f"action {name}{flag}"
        if summary:
            line += f" {summary}"
        return line

    if kind == "agent_end":
        outcome = payload.get("outcome") if isinstance(payload.get("outcome"), dict) else {}
        status = outcome.get("status", "?")
        reason = outcome.get("reason")
        line = f"outcome {status}"
        if reason:
            line += f" {_clip(reason, 72)}"
        return line

    if kind in {"api_pause", "budget_pause"}:
        label = "api" if kind == "api_pause" else "budget"
        reason = payload.get("reason")
        line = f"pause {label}"
        if reason:
            line += f" {_clip(reason, 72)}"
        return line

    if kind == "api_error":
        return f"error api {payload.get('type', '?')} status={payload.get('status', '?')}"

    subphase = _subphase_line(kind, payload)
    if subphase:
        return subphase

    return None
