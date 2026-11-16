"""Measured run summaries; fake sessions do not establish model quality."""

_EVIDENCE_KEYS = ("workload_hash", "candidate_wheel_sha256", "source_hash",
                  "implemented_member_ids", "native_entry_points", "deferred_members",
                  "rejection_reason")


def normalize_search_measurement(payload):
    """Accept a top-level comparison or a nested measurement as one record.

    Legacy search events stored the comparison beside the receipt. Later
    artifacts nested the full measurement. Both remain readable. Search rows
    stay unaccepted until a separate final confirmation says otherwise.
    """
    if not isinstance(payload, dict):
        return None
    measured = payload.get("measurement") if isinstance(payload.get("measurement"), dict) else None
    if measured is None and isinstance(payload.get("performance"), dict):
        measured = payload["performance"]
    if measured is None and isinstance(payload.get("comparison"), dict):
        measured = payload
    if not isinstance(measured, dict) or not (
            isinstance(measured.get("comparison"), dict) or isinstance(payload.get("comparison"), dict)):
        return None
    if not isinstance(measured.get("comparison"), dict) and isinstance(payload.get("comparison"), dict):
        measured = {**measured, "comparison": payload["comparison"]}
    binding = payload.get("binding") if isinstance(payload.get("binding"), dict) else {}
    lifted = {}
    for key in _EVIDENCE_KEYS:
        if measured.get(key) in (None, "") and payload.get(key) not in (None, ""):
            lifted[key] = payload[key]
        elif measured.get(key) in (None, "") and binding.get(key) not in (None, ""):
            lifted[key] = binding[key]
    if lifted:
        measured = {**measured, **lifted}
    if payload.get("gain") is False and not measured.get("rejection_reason"):
        comparison = measured.get("comparison") or {}
        reason = "search candidate did not clear the 1% confidence gate"
        if comparison.get("regressions"):
            reason = "search candidate has a supported regression"
        elif measured.get("outputs_equivalent") is False:
            reason = "search candidate changed observable results"
        elif measured.get("native_calls_verified") is False:
            reason = "search candidate did not show native-call evidence"
        measured = {**measured, "rejection_reason": reason, "measurement_mode": measured.get("measurement_mode") or "search"}
    return measured


def _event_measurement(event):
    payload = event.get("payload", {})
    if not isinstance(payload, dict):
        return None
    if event.get("kind") in {"optimizer_search_round", "project_benchmark", "project_result"}:
        return normalize_search_measurement(payload)
    performance = payload.get("performance") if isinstance(payload.get("performance"), dict) else None
    if isinstance(performance, dict):
        return normalize_search_measurement(performance) or performance
    return None


def project_speedup_summary(events):
    from .project_analysis import summarize_performance
    accepted = next((e["payload"] for e in reversed(events)
                     if e["kind"] == "project_result" and e["payload"].get("accepted_commit")), None)
    candidates = []
    for event in events:
        performance = _event_measurement(event)
        if isinstance(performance, dict):
            candidates.append((event, performance))
    selected = next(((event, performance) for event, performance in reversed(candidates)
                     if event.get("kind") == "project_result" and
                     event.get("payload", {}).get("accepted_commit")), None)
    if selected is None:
        selected = next(((event, performance) for event, performance in reversed(candidates)
                         if event.get("kind") == "project_benchmark"), None)
    if selected is None:
        selected = next(((event, performance) for event, performance in reversed(candidates)
                         if event.get("kind") == "optimizer_search_round"), None)
    if selected is None and candidates:
        selected = candidates[-1]
    if selected is None:
        return None
    evidence = selected[1]
    return summarize_performance(evidence)


def project_performance_evidence(events):
    """Expose every measured stage and keep search evidence distinct from acceptance."""
    from .project_analysis import summarize_performance
    accepted = next((event.get("payload", {}) for event in reversed(events)
                     if event.get("kind") == "project_result" and
                     event.get("payload", {}).get("accepted_commit")), None)
    rows = []
    for event in events:
        payload = event.get("payload", {})
        measured = _event_measurement(event)
        if not isinstance(measured, dict):
            continue
        search = event.get("kind") == "optimizer_search_round" or measured.get("measurement_mode") == "search"
        accepted_row = bool(not search and accepted and event.get("kind") == "project_result" and
                            payload.get("accepted_commit"))
        rows.append({"stage": "search" if search else "final",
            "accepted": accepted_row,
            "acceptance": "accepted" if accepted_row else "unaccepted",
            "event_kind": event.get("kind"), "region_id": payload.get("region_id"),
            **summarize_performance(measured),
            "regressions": (measured.get("comparison") or {}).get("regressions", []),
            "implemented_member_ids": list(measured.get("implemented_member_ids") or payload.get("implemented_member_ids") or []),
            "native_entry_points": list(measured.get("native_entry_points") or payload.get("native_entry_points") or []),
            "source_hash": measured.get("source_hash"),
            "rejection_reason": None if accepted_row else measured.get("rejection_reason")})
    return rows


def report(store):
    rows = []
    for run in store.runs():
        events = store.events(run["id"])
        usage = [e["payload"] for e in events if e["kind"] == "usage"]
        api_timing = [e["payload"] for e in events if e["kind"] == "api_timing"]
        tool_timing = [e["payload"] for e in events if e["kind"] == "tool_timing"]
        tool_seconds = {}
        for item in tool_timing:
            tool_seconds[item["name"]] = tool_seconds.get(item["name"], 0.0) + float(item["elapsed_seconds"])
        settled = {u["reservation"] for u in usage}
        outstanding = [e["payload"] for e in events if e["kind"] == "reservation" and e["payload"]["id"] not in settled]
        performance = [e["payload"] for e in events if e["kind"] == "performance_state"]
        optimized = [e["payload"] for e in events if e["kind"] == "performance_accepted"]
        project = run["metadata"].get("project", {})
        project_metadata = project if isinstance(project, dict) else {}
        project_acceptance = next((e["payload"] for e in reversed(events)
                                   if e["kind"] == "project_result" and e["payload"].get("accepted_commit")), None)
        search_rounds = [e["payload"] for e in events if e["kind"] == "optimizer_search_round"]
        terminal = next((e["payload"] for e in reversed(events)
                         if e["kind"] == "project_result"), {})
        optimization = project_acceptance.get("optimization", {}) if project_acceptance else {}
        rows.append({"run_id": run["id"], "module": run["metadata"].get("module"),
                     "project_id": run["metadata"].get("project_id"),
                     "library": project_metadata.get("name") or (project if isinstance(project, str) else None),
                     "source_hash": project_metadata.get("source_hash"),
                     "state": run["state"],
                     "turns": len(store.events(run["id"], "reservation")),
                     "tokens": sum(u["tokens"] for u in usage), "cost_usd": round(sum(u["cost"] for u in usage), 8),
                     "timing": {"model_requests": len(api_timing),
                         "api_seconds": round(sum(float(item["elapsed_seconds"]) for item in api_timing), 3),
                         "request_bytes": sum(int(item["request_bytes"]) for item in api_timing),
                         "average_request_bytes": round(sum(int(item["request_bytes"]) for item in api_timing) /
                             len(api_timing)) if api_timing else 0,
                         "tool_seconds": {name: round(seconds, 3) for name, seconds in sorted(tool_seconds.items())}},
                     "unsettled_cost_reserve_usd": round(sum(r["cost"] for r in outstanding), 8),
                     "seconds": round((events[-1]["at"] if events else run["created"]) - run["created"], 3),
                     "reviews": len(store.events(run["id"], "review")) +
                               len(store.events(run["id"], "implementation_review")),
                     "accepted_commit": (project_acceptance or {}).get("accepted_commit") or
                                        next((e["payload"]["commit"] for e in events if e["kind"] == "accepted"), None),
                     "project_acceptance": project_acceptance,
                     "optimizer": ({"search_rounds": len(search_rounds),
                         "measurement_mode": "search" if search_rounds else None,
                         "timing_seconds": round(sum(float(row.get("timing_seconds", 0) or 0)
                                                      for row in search_rounds), 3),
                         "hotspots": optimization.get("hotspots", []),
                         "best_checkpoint": optimization.get("best_checkpoint") or
                                            terminal.get("best_checkpoint"),
                         "no_gain_streak": optimization.get("no_gain_streak",
                             search_rounds[-1].get("no_gain_streak") if search_rounds else None),
                         "stop_reason": optimization.get("stop_reason") or terminal.get("stop_reason")}
                         if search_rounds or optimization else None),
                     "speedup_summary": project_speedup_summary(events),
                     "performance_evidence": project_performance_evidence(events),
                     "performance_state": performance[-1]["state"] if performance else None,
                     "performance_commit": optimized[-1]["commit"] if optimized else None})
    return {"runs": rows}
