"""Measured run summaries; fake sessions do not establish model quality."""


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
        rows.append({"run_id": run["id"], "module": run["metadata"].get("module"),
                     "project_id": run["metadata"].get("project_id"),
                     "library": project.get("name"), "source_hash": project.get("source_hash"),
                     "state": run["state"],
                     "turns": len(store.events(run["id"], "reservation")),
                     "tokens": sum(u["tokens"] for u in usage), "cost_usd": round(sum(u["cost"] for u in usage), 8),
                     "unsettled_cost_reserve_usd": round(sum(r["cost"] for r in outstanding), 8),
                     "seconds": round((events[-1]["at"] if events else run["created"]) - run["created"], 3),
                     "reviews": len(store.events(run["id"], "review")),
                     "accepted_commit": next((e["payload"]["commit"] for e in events if e["kind"] == "accepted"), None),
                     "performance_state": performance[-1]["state"] if performance else None,
                     "performance_commit": optimized[-1]["commit"] if optimized else None})
    return {"runs": rows, "live_proof": "pending: three real Mac runs with independent approvals"}
