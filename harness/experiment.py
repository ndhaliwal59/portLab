"""Measured experiment allowances for one operation and one run.

A completed measurement consumes allowance. Correctness, build, and
infrastructure retries do not. Shape claims, scope requests, and source edits
do not extend the allowance by themselves.
"""
from __future__ import annotations

import hashlib
import json

INITIAL_ALLOWANCE = 4
EXTENSION_SIZE = 2
MAX_PER_OPERATION = 8
MAX_PER_RUN = 16
MAX_CROSSING_EXTENSIONS = 2
GAIN_THRESHOLD = 1 / (1 - 0.01)


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def candidate_fingerprint(*, task_id, parent_checkpoint, strategy, scope, source_fingerprint):
    return hashlib.sha256(_canonical({
        "task": task_id, "parent": parent_checkpoint, "strategy": strategy,
        "scope": sorted(scope or []), "source": source_fingerprint,
    }).encode()).hexdigest()


def measured_rounds(rounds, operation_id):
    """Correct paired measurements. Failures before a measurement do not count."""
    rows = []
    for row in rounds or []:
        if row.get("region_id") != operation_id or row.get("infrastructure"):
            continue
        if (row.get("outputs_equivalent") and row.get("native_calls_verified") and
                isinstance(row.get("comparison"), dict)):
            rows.append(row)
    return rows


def _lower_bound(row):
    interval = ((row.get("comparison") or {}).get("overall") or {}).get("speedup_ci95")
    if isinstance(interval, list) and len(interval) == 2 and isinstance(interval[0], (int, float)):
        return float(interval[0])
    return None


def _supported_gain(row):
    lower = _lower_bound(row)
    comparison = row.get("comparison") or {}
    return (lower is not None and lower >= GAIN_THRESHOLD and
            not comparison.get("regressions") and not comparison.get("timing_calibration_incomplete"))


def _crossing_reduction(before, after):
    if not before or not after:
        return False
    previous = sum(int(value) for value in (before.get("native_crossings") or {}).values())
    current = sum(int(value) for value in (after.get("native_crossings") or {}).values())
    if previous <= 0 or current > previous * 0.75:
        return False
    return not (after.get("comparison") or {}).get("regressions")


def extension_justified(rounds_since_grant):
    """New evidence since the previous allowance: a 1% gain or fewer crossings."""
    if not rounds_since_grant:
        return None
    latest = rounds_since_grant[-1]
    if _supported_gain(latest):
        return "supported-api-gain"
    previous = rounds_since_grant[-2] if len(rounds_since_grant) > 1 else None
    if previous and _crossing_reduction(previous, latest):
        return "crossing-reduction"
    return None


def allowance_for(state, operation_id):
    recorded = (state.get("experiment_allowance") or {}).get(operation_id)
    if isinstance(recorded, int) and recorded > 0:
        return recorded
    return INITIAL_ALLOWANCE


def run_measured_count(rounds):
    return sum(1 for row in rounds or []
               if not row.get("infrastructure") and row.get("outputs_equivalent")
               and row.get("native_calls_verified"))


def measurement_count(state, operation_id=None):
    reservations = state.get("search_measurements")
    if reservations is None:
        return (run_measured_count(state.get("rounds")) if operation_id is None
                else len(measured_rounds(state.get("rounds"), operation_id)))
    keys = set()
    count = 0
    for row in reservations:
        if operation_id is not None and row.get("region_id") != operation_id:
            continue
        key = row.get("key")
        if key is None:
            count += 1
        elif key not in keys:
            keys.add(key)
            count += 1
    return count


def reserve_measurement(state, operation_id, key, session):
    """Reserve one measurement slot idempotently across controller restarts."""
    reservations = state.setdefault("search_measurements", [])
    existing = next((row for row in reservations if row.get("key") == key), None)
    if existing is not None:
        existing["session"] = session
        return False
    reservations.append({"region_id": operation_id, "key": key, "session": session})
    return True


def consider_extension(state, operation_id):
    """Extend by two when new evidence exists. Return the reason or None."""
    allowance = allowance_for(state, operation_id)
    if allowance + EXTENSION_SIZE > MAX_PER_OPERATION:
        return None
    if measurement_count(state) + EXTENSION_SIZE > MAX_PER_RUN:
        return None
    grant_at = int((state.get("allowance_marks") or {}).get(operation_id, 0))
    since = measured_rounds(state.get("rounds"), operation_id)[grant_at:]
    reason = extension_justified(since)
    if reason is None:
        return None
    crossing_counts = state.setdefault("crossing_extensions", {})
    if reason == "crossing-reduction" and int(crossing_counts.get(operation_id, 0)) >= MAX_CROSSING_EXTENSIONS:
        return None
    state.setdefault("experiment_allowance", {})[operation_id] = allowance + EXTENSION_SIZE
    state.setdefault("allowance_marks", {})[operation_id] = len(measured_rounds(state.get("rounds"), operation_id))
    if reason == "crossing-reduction":
        crossing_counts[operation_id] = int(crossing_counts.get(operation_id, 0)) + 1
    state.setdefault("extension_reasons", {}).setdefault(operation_id, []).append(reason)
    return reason


def repeated_strategy(rounds, operation_id, strategy):
    return any(row.get("region_id") == operation_id and row.get("strategy") == strategy
               and not row.get("gain") and not row.get("infrastructure")
               for row in rounds or [])


def _region_identity(region):
    if region.get("region_id"):
        return region["region_id"]
    if region.get("writer_task_id"):
        return region["writer_task_id"]
    if region.get("task_id"):
        return region["task_id"]
    relative = region.get("file") or ""
    if relative.startswith("reference/"):
        relative = relative[len("reference/"):]
    qualname = region.get("qualname") or region.get("function") or ""
    line = region.get("line")
    if line in (None, ""):
        return f"{relative}::{qualname}"
    return f"{relative}::{qualname}::{line}"


def measured_experiment_action(state, inventory, operation_id):
    """Choose continue, next, review, or stop from measured evidence."""
    if state.get("single_baseline"):
        return "review" if state.get("best_wheel_sha256") else "stop"
    measured = measured_rounds(state.get("rounds"), operation_id)
    allowance = allowance_for(state, operation_id)
    gained = any(_supported_gain(row) or row.get("gain") for row in measured)
    completed = set(state.get("completed_regions") or [])
    following = next((region for region in inventory or []
                      if _region_identity(region) not in {*completed, operation_id}), None)
    retained = bool(state.get("best_wheel_sha256"))
    if measurement_count(state) >= MAX_PER_RUN:
        return "review" if retained else "stop"
    if not gained or state.get("pending_member_ids"):
        if measurement_count(state, operation_id) < allowance or consider_extension(state, operation_id):
            return "continue"
    if following is not None:
        return "next"
    return "review" if retained else "stop"


def classify_termination(state, payload=None):
    """Separate evidence, implementation, exhaustion, and measured performance."""
    payload = payload or {}
    blocker = payload.get("blocker") if isinstance(payload.get("blocker"), dict) else {}
    code = str(blocker.get("code") or "")
    reason = str(payload.get("stop_reason") or payload.get("reason") or "")
    terminal = str(payload.get("terminal_state") or state or "")
    if code == "model-provider-unavailable":
        return "implementation-provider-blocker"
    if state == "blocked" or code or "evidence" in reason or "workload" in code:
        return "workload-or-evidence-blocker"
    if terminal in {"writer_failed", "checks_failed"} or state in {"writer_failed", "checks_failed"}:
        return "implementation-failure"
    if terminal in {"cumulative_repair_limit", "cumulative_repair_stalled"}:
        diagnostic = payload.get("diagnostic") or {}
        receipt = (diagnostic.get("receipt") or diagnostic.get("performance") or {})
        performance = payload.get("performance") or {}
        measured = any(type(row.get("process_pairs")) is int and row["process_pairs"] > 0
                       and row.get("candidate_wheel_sha256") for row in
                       ([receipt] if diagnostic.get("stage") == "performance" else []) + [performance])
        return "measured-performance-failure" if measured else "implementation-failure"
    if "search_exhausted" in terminal or "search_exhausted" in reason or "exhaust" in reason:
        return "exhausted-exploration"
    if state in {"performance_failed", "final_performance_confirmation_failed"} or "performance" in terminal:
        return "measured-performance-failure"
    if state == "discovery_complete":
        return "discovery-complete"
    if state in {"accepted", "no_worthwhile_hotspot"}:
        return "measured-performance-failure" if state != "accepted" else "accepted"
    return "in-progress"
