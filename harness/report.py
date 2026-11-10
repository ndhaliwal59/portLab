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
        settled = {u["reservation"] for u in usage}
        outstanding = [e["payload"] for e in events if e["kind"] == "reservation" and e["payload"]["id"] not in settled]
        performance = [e["payload"] for e in events if e["kind"] == "performance_state"]
        optimized = [e["payload"] for e in events if e["kind"] == "performance_accepted"]
        project = run["metadata"].get("project", {})
        project_acceptance = next((e["payload"] for e in reversed(events)
                                   if e["kind"] == "project_result" and e["payload"].get("accepted_commit")), None)
        rows.append({"run_id": run["id"], "module": run["metadata"].get("module"),
                     "project_id": run["metadata"].get("project_id"),
                     "library": project.get("name"), "source_hash": project.get("source_hash"),
                     "state": run["state"],
                     "turns": len(store.events(run["id"], "reservation")),
                     "tokens": sum(u["tokens"] for u in usage), "cost_usd": round(sum(u["cost"] for u in usage), 8),
                     "unsettled_cost_reserve_usd": round(sum(r["cost"] for r in outstanding), 8),
                     "seconds": round((events[-1]["at"] if events else run["created"]) - run["created"], 3),
                     "reviews": len(store.events(run["id"], "review")) +
                               len(store.events(run["id"], "implementation_review")),
                     "accepted_commit": (project_acceptance or {}).get("accepted_commit") or
                                        next((e["payload"]["commit"] for e in events if e["kind"] == "accepted"), None),
                     "project_acceptance": project_acceptance,
                     "speedup_summary": project_speedup_summary(events),
                     "performance_state": performance[-1]["state"] if performance else None,
                     "performance_commit": optimized[-1]["commit"] if optimized else None})
    return {"runs": rows, "live_proof": "pending: three real Mac runs with independent approvals"}
