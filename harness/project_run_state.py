"""Persistent run identity, optimizer progress, and repair decisions."""
from __future__ import annotations

import json
from pathlib import Path
import uuid

from .project_analysis import summarize_performance
from .runtime import dump
from .discovery import SCHEMA as DISCOVERY_SCHEMA, POLICY_FINGERPRINT, DISCOVERY_EVIDENCE_VERSION
from .runlog import close_open_phase, phase_start, run_finished_payload
from . import project_writer


def _review_repair_resume_state(project_root, run_id, max_fix_rounds):
    """Detect a completed ranked search awaiting bounded independent-review fixes."""
    state_path = (Path(project_root) / ".tasks" / ("project-worker-" + run_id) /
                  "runs/controller/optimizer-state.json")
    if not state_path.is_file() or state_path.is_symlink():
        return False
    try:
        state = json.loads(state_path.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    rounds = int(state.get("review_fix_rounds", 0))
    return (rounds < max_fix_rounds and (
        state.get("phase") in {"review_pending", "review_fix"} or
        (state.get("phase") == "complete" and
         state.get("terminal_state") == "implementation_review_rejected")))


def _controller_root(spec):
    project_root = Path(spec.root).resolve()
    if project_root.parent.name != "projects" or project_root.parent.parent.name != "runs":
        raise ValueError("project root is outside the controller's runs/projects directory")
    return project_root.parent.parent.parent


def create_project_run(spec, store, *, stop_after_discovery=False,
                       workflow=None, targets=None, target_digest=None):
    run_id = uuid.uuid4().hex[:12]
    metadata = {"project_id": spec.id, "project": spec.metadata(),
                "source_hash": spec.source_hash, "guide_hash": spec.guide_hash,
                "configuration_hash": spec.configuration_hash,
                "workload_hash": getattr(spec, "workload_hash", None),
                "discovery_evidence_version": DISCOVERY_EVIDENCE_VERSION,
                "phase": "research"}
    if stop_after_discovery:
        metadata["stop_after_discovery"] = True
    if workflow is not None:
        metadata.update(workflow=workflow, targets=targets, target_workload_hash=target_digest)
    store.create(run_id, metadata)
    store.state(run_id, "created")
    return run_id


def _run_result(store, run_id, state, payload):
    from .experiment import classify_termination
    if isinstance(payload.get("performance"), dict):
        payload = {**payload, "speedup_summary": summarize_performance(payload["performance"])}
    payload = {**payload, "state": state, "status": state,
               "termination_class": payload.get("termination_class") or classify_termination(state, payload)}
    close_open_phase(store, run_id)
    store.event(run_id, "project_result", payload)
    finished = run_finished_payload(store, run_id, state, payload)
    store.event_once(run_id, "run_finished", "state", finished)
    store.state(run_id, state)
    return {"run_id": run_id, "state": state, **payload}


def _boundary_key(member_ids):
    return "\n".join(sorted({str(item) for item in member_ids if item}))


def _close_measured_members(state, implemented, *, gained, promising):
    """Record one experiment. Close only its members when it is retained or finished."""
    key = _boundary_key(implemented)
    failures = state.setdefault("boundary_failures", {})
    count = int(failures.get(key, 0))
    measured = state.setdefault("measured_member_ids", [])
    for member_id in implemented:
        if member_id not in measured:
            measured.append(member_id)
    if gained:
        retained = state.setdefault("retained_member_ids", [])
        for member_id in implemented:
            if member_id not in retained:
                retained.append(member_id)
    finished = gained or count >= 2 or not promising
    if finished:
        closed = state.setdefault("closed_member_ids", [])
        for member_id in implemented:
            if member_id not in closed:
                closed.append(member_id)
    return count


def _next_open_task(inventory, state):
    """Highest-ranked task without a result; member overlap never closes a task."""
    completed = set(state.get("completed_regions") or [])
    for region in inventory:
        if project_writer._stable_region_id(region) in completed:
            continue
        return region
    return None


def _complete_ranked_region_and_advance(path, state, inventory, region_id, outcome, *,
                                        store=None, run_id=None, **evidence):
    """Close one boundary. Another untested positive boundary stays open."""
    _complete_optimizer_region(path, state, region_id, outcome,
                               store=store, run_id=run_id, **evidence)
    next_region = project_writer._next_ranked_region(inventory, state["completed_regions"])
    if next_region is not None:
        state["no_gain_streak"] = 0
        state["phase"] = "searching-ranked-regions"
        state.pop("stop_reason", None)
        state["terminal_state"] = None
        dump(path, state)
        return next_region
    if state.get("best_wheel_sha256"):
        state["phase"] = "review_pending"
        state["terminal_state"] = None
        dump(path, state)
        return None
    state.update(phase="complete", terminal_state="no_worthwhile_hotspot",
                 stop_reason="no_untested_boundary_with_positive_estimated_gain")
    dump(path, state)
    return None


def _exhausted_performance_state(single_baseline):
    """A missed final gate after the queued tasks is performance_failed."""
    return "performance_failed" if single_baseline else "final_performance_confirmation_failed"


def _function_reprofile(before_rows, after_rows):
    """Controller-side per-function comparison. No model session."""
    before = {row.get("function"): row.get("self_seconds") for row in before_rows or [] if row.get("function")}
    after = {row.get("function"): row.get("self_seconds") for row in after_rows or [] if row.get("function")}
    return [{"function": name, "before_self_seconds": before.get(name),
             "after_self_seconds": after.get(name)}
            for name in sorted(set(before) | set(after))]


def _rounds_for_region(state, region_id):
    return [row for row in state.get("rounds", []) if row.get("region_id") == region_id]


def _active_boundary_rounds(state, region_id):
    rows = _rounds_for_region(state, region_id)
    if rows and rows[-1].get("boundary_key"):
        key = rows[-1]["boundary_key"]
        return [row for row in rows if row.get("boundary_key") == key]
    return rows


def _needs_regression_repair(state, region_id, max_region_rounds):
    """Give a correct primary winner one chance to repair a measured regression."""
    measured = _active_boundary_rounds(state, region_id)
    if len(measured) != 1 or int(max_region_rounds) < 2:
        return False
    latest = measured[-1]
    comparison = latest.get("comparison") or {}
    interval = (comparison.get("overall") or {}).get("speedup_ci95")
    return bool(latest.get("outputs_equivalent") and latest.get("native_calls_verified") and
        comparison.get("regressions") and not comparison.get("timing_calibration_incomplete") and
        isinstance(interval, list) and len(interval) == 2 and interval[0] >= 1 / (1 - .01))


def _needs_promising_repair(state, region_id, max_region_rounds):
    """One repair when a correct result is positive but has not cleared the 1% gate."""
    measured = _active_boundary_rounds(state, region_id)
    if len(measured) != 1 or int(max_region_rounds) < 2:
        return False
    latest = measured[-1]
    if latest.get("gain") or latest.get("infrastructure"):
        return False
    if not latest.get("outputs_equivalent") or not latest.get("native_calls_verified"):
        return False
    comparison = latest.get("comparison") or {}
    if comparison.get("timing_calibration_incomplete") or comparison.get("regressions"):
        return False
    overall = comparison.get("overall") or {}
    interval = overall.get("speedup_ci95")
    speedup = overall.get("speedup")
    gate = 1 / (1 - .01)
    if not isinstance(interval, list) or len(interval) != 2 or interval[0] >= gate:
        return False
    return (isinstance(speedup, (int, float)) and not isinstance(speedup, bool) and speedup > 1) or interval[1] > 1


def _search_round_action(state, inventory, region_id, max_region_rounds):
    """Choose continue, next, review, or stop from measured evidence."""
    from .experiment import measured_experiment_action
    return measured_experiment_action(state, inventory, region_id)


def _region_failure_action(state, inventory, region_id):
    """Choose next, review, or terminal after a region cannot be implemented.

    An implementation failure does not discard an unrelated untested boundary.
    """
    if state.get("single_baseline"):
        return "review" if state.get("best_wheel_sha256") else "terminal"
    following = project_writer._next_ranked_region(inventory, [*state.get("completed_regions", []), region_id])
    if following is not None or state.get("pending_member_ids"):
        return "next"
    return "review" if state.get("best_wheel_sha256") else "terminal"


def _final_confirmation_action(repairs, confirmation, expected_wheel):
    """Allow one repair after a missed final gate, then stop."""
    missed = (not isinstance(confirmation, dict) or
              not confirmation.get("final_gate_passed") or
              confirmation.get("candidate_wheel_sha256") != expected_wheel)
    if not missed:
        return "accept"
    if int(repairs) >= 1:
        return "stop"
    return "repair"


def _same_acceleration_fingerprints(spec, metadata, state=None):
    for key in ("source_hash", "guide_hash", "configuration_hash"):
        if metadata.get(key) != getattr(spec, key, None):
            return False
    recorded_workload = metadata.get("workload_hash")
    current_workload = getattr(spec, "workload_hash", None)
    if recorded_workload and current_workload and recorded_workload != current_workload:
        return False
    if state == "no_worthwhile_hotspot" and metadata.get(
            "discovery_evidence_version") != DISCOVERY_EVIDENCE_VERSION:
        return False
    return True


def finished_acceleration_result(spec, store, run_id=None):
    """Return a finished no-speedup or accepted result for these fingerprints.

    A missing result means the caller may start or resume real work. A finished
    result must not start another writer.
    """
    chosen = None
    if run_id is not None:
        run = store.run(run_id)
        if run["metadata"].get("project_id") != spec.id:
            raise ValueError("resume project does not match the persisted optimization run")
        if run["state"] not in FINISHED_ACCELERATION_STATES:
            return None
        if not _same_acceleration_fingerprints(spec, run["metadata"], run["state"]):
            raise ValueError("resume is bound to a different approved fingerprint")
        chosen = run
    else:
        for run in reversed(store.runs()):
            metadata = run["metadata"]
            if (metadata.get("project_id") == spec.id and
                    run["state"] in FINISHED_ACCELERATION_STATES and
                    _same_acceleration_fingerprints(spec, metadata, run["state"])):
                chosen = run
                break
    if chosen is None:
        return None
    results = store.events(chosen["id"], "project_result")
    if chosen["state"] == "no_worthwhile_hotspot":
        old_payload = results[-1]["payload"] if results else {}
        skipped = old_payload.get("skipped_packets", [])
        if skipped and any(packet.get("outcome") != "diagnostic_rejected" for packet in skipped):
            return None
    payload = results[-1]["payload"] if results else {}
    return {"run_id": chosen["id"], "state": chosen["state"], "reused": True, **payload}


def _complete_blocked_writer_region(path, state, inventory, region_id, writer_result,
                                    *, store=None, run_id=None):
    """Record an explicit implementation blocker and advance the ranked search."""
    result = writer_result if isinstance(writer_result, dict) else {}
    blockers = result.get("blockers", [])
    if not isinstance(blockers, list):
        blockers = [str(blockers)]
    return _complete_ranked_region_and_advance(path, state, inventory, region_id,
        "writer_blocked", store=store, run_id=run_id,
        writer_status=result.get("status"),
        writer_blockers=[str(item) for item in blockers],
        writer_notes=result.get("notes"))


def _optimizer_state(task_root, spec, run_id, workload_hash_value, writer_base):
    path = Path(task_root) / "runs/controller/optimizer-state.json"
    identity = {"schema_version": 6, "task_schema": DISCOVERY_SCHEMA,
                "discovery_policy_fingerprint": POLICY_FINGERPRINT, "run_id": run_id,
                "project_id": spec.id, "source_hash": spec.source_hash,
                "configuration_hash": spec.configuration_hash,
                "guide_hash": spec.guide_hash, "workload_hash": workload_hash_value}
    if path.is_file():
        state = json.loads(path.read_text())
        if state.get("schema_version") != 6:
            raise ValueError("optimizer state predates deterministic operation tasks; keep it for reporting and start a fresh isolated run")
        if any(state.get(key) != value for key, value in identity.items()):
            raise ValueError("resumed optimizer state has stale project or workload fingerprints")
        state.setdefault("completed_regions", [])
        state.setdefault("region_results", {})
        state.setdefault("output_paths", [])
        state.setdefault("test_paths", [])
        state.setdefault("rounds", [])
        state.setdefault("no_gain_streak", 0)
        state.setdefault("single_baseline", False)
        state.setdefault("round", 0)
        state.setdefault("phase", "operation-writer")
        for key in ("assigned_member_ids", "implemented_member_ids", "deferred_members",
                    "measured_member_ids", "retained_member_ids", "closed_member_ids",
                    "pending_member_ids"):
            state.setdefault(key, [])
        state.setdefault("boundary_failures", {})
        return path, state
    state = {**identity, "phase": "operation-writer", "experiment_policy": "measured-v1",
             "experiment_allowance": {}, "crossing_extensions": {}, "allowance_marks": {},
             "attempts": {},
             "completed_regions": [], "region_results": {},
             "round": 0, "rounds": [], "no_gain_streak": 0,
             "output_paths": [], "test_paths": [], "single_baseline": False,
             "assigned_member_ids": [], "implemented_member_ids": [], "deferred_members": [],
             "measured_member_ids": [], "retained_member_ids": [], "closed_member_ids": [],
             "pending_member_ids": [], "boundary_failures": {},
             "best_commit": writer_base, "best_source_fingerprint": None,
             "best_wheel_sha256": None, "best_evidence": None}
    dump(path, state)
    return path, state


def _reactivate_review_repair(state, max_fix_rounds=7):
    """Resume a bounded, reviewer-requested fix cycle from its best checkpoint."""
    if (state.get("phase") != "complete" or
            state.get("terminal_state") != "implementation_review_rejected" or
            int(state.get("review_fix_rounds", 0)) >= max_fix_rounds):
        return False
    state.update(phase="review_pending", no_gain_streak=max(2, int(state.get("no_gain_streak", 0))),
        terminal_state=None, stop_reason=None)
    return True


def _review_fix_failure_evidence(stage, *, outcome=None, changed=None,
                                 verification=None, performance=None):
    """Keep concrete failed-fix evidence for the next bounded remediation round."""
    result = {"stage": stage}
    if outcome is not None:
        result["writer_status"] = getattr(outcome, "status", None)
        result["writer_reason"] = getattr(outcome, "reason", None)
        result["writer_result"] = getattr(outcome, "result", None)
    if changed is not None:
        result["changed_paths"] = sorted(changed)
    if verification is not None:
        result["verification"] = verification
    if performance is not None:
        result["performance"] = performance
    return result


def _complete_optimizer_region(path, state, region_id, outcome, *, store=None,
                               run_id=None, **evidence):
    """Persist a terminal experiment so a resumed run advances in rank order."""
    completed = state.setdefault("completed_regions", [])
    if region_id not in completed:
        completed.append(region_id)
    result = {"outcome": outcome, **evidence}
    if state.get("pending_member_ids"):
        result["unresolved_member_ids"] = list(state["pending_member_ids"])
    state.setdefault("region_results", {})[region_id] = result
    state["phase"] = "searching-ranked-regions"
    dump(path, state)
    if store is not None and run_id:
        payload = {"region_id": region_id, "rank": len(completed), "outcome": outcome,
                   "rounds": len(state.get("rounds", [])),
                   "gain": evidence.get("final_speedup_ci95"),
                   "checkpoint": state.get("best_commit"),
                   "wheel": state.get("best_wheel_sha256"),
                   "stop_reason": state.get("stop_reason"), "region_key": region_id}
        store.event_once(run_id, "region_outcome", "region_key", payload)


def _record_optimizer_round(state, receipt):
    """Apply a complete search measurement once and update the plateau counter."""
    receipt_hash = receipt.get("receipt_hash")
    if not isinstance(receipt_hash, str) or not receipt_hash:
        raise ValueError("optimizer round receipt needs a stable hash")
    rounds = state.setdefault("rounds", [])
    if any(row.get("receipt_hash") == receipt_hash for row in rounds):
        return False
    expected_round = int(state.get("round", 0)) + 1
    if receipt.get("round") != expected_round:
        raise ValueError("optimizer round receipt is stale or out of sequence")
    gain = bool(receipt.get("gain"))
    rounds.append(receipt)
    state["round"] = expected_round
    if receipt.get("infrastructure"):
        state["phase"] = "search-round-complete"
        return True
    key = receipt.get("boundary_key") or receipt.get("region_id") or ""
    failures = state.setdefault("boundary_failures", {})
    failures[key] = 0 if gain else int(failures.get(key, 0)) + 1
    state["no_gain_streak"] = int(failures.get(key, 0))
    implemented = list(receipt.get("implemented_member_ids") or [])
    if implemented:
        measured = state.setdefault("measured_member_ids", [])
        for member_id in implemented:
            if member_id not in measured:
                measured.append(member_id)
        if gain:
            retained = state.setdefault("retained_member_ids", [])
            for member_id in implemented:
                if member_id not in retained:
                    retained.append(member_id)
    state["phase"] = "search-round-complete"
    return True


def _search_candidate_gain(performance):
    """Retain a correct primary winner for review when fallback evidence is inconclusive.

    Search selects candidates for stricter post-review confirmation. It must
    reject a supported regression, but an inconclusive fallback interval is a
    reason to gather more final samples, not evidence that the primary hotspot
    is unprofitable. Final acceptance still uses ``paired_compare(..., .05)``.
    """
    comparison = performance.get("comparison") or {}
    overall = comparison.get("overall") or {}
    interval = overall.get("speedup_ci95")
    if (not performance.get("outputs_equivalent") or
            not performance.get("native_calls_verified") or
            comparison.get("regressions") or
            comparison.get("timing_calibration_incomplete") or
            not isinstance(interval, list) or len(interval) != 2):
        return False
    return interval[0] >= 1 / (1 - .01)


def _phase(store, run_id, phase, **evidence):
    phase_start(store, run_id, phase, **evidence)
    store.event(run_id, "project_phase", {"phase": phase, **evidence})
    store.state(run_id, phase)


FINISHED_ACCELERATION_STATES = {"no_worthwhile_hotspot", "accepted"}
