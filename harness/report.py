"""Measured run summaries; fake sessions do not establish model quality."""


def project_speedup_summary(events):
    from .project_analysis import summarize_performance
    accepted = next((e["payload"] for e in reversed(events)
                     if e["kind"] == "project_result" and e["payload"].get("accepted_commit")), None)
    evidence = accepted or next((e["payload"] for e in reversed(events)
        if isinstance(e["payload"].get("performance"), dict) or
        (e["kind"] == "project_benchmark" and "comparison" in e["payload"])), None)
    if evidence is None:
        return None
    performance = evidence.get("performance") if isinstance(evidence.get("performance"), dict) else evidence
    return summarize_performance(performance)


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
                     "performance_state": performance[-1]["state"] if performance else None,
                     "performance_commit": optimized[-1]["commit"] if optimized else None})
    return {"runs": rows}
