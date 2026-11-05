"""Resumable performance continuation of an accepted run, never a new port."""
from __future__ import annotations
import asyncio
import json

from .agent import run_agent
from .budget import Budget
from .git import Git
from .performance import Benchmarker, benchmark_hash, compare, source_fingerprint
from .runtime import ROOT
from .workflow import registry_for, reviewer_prompt, system_for


def summary(report):
    return {k: report[k] for k in ("passed", "fingerprint", "geomean_speedup", "bottlenecks", "profile") if k in report} | {
        "cases": [{k: c[k] for k in ("name", "upstream_ns", "native_ns", "speedup", "ci95")}
                  for c in report.get("cases", [])]}


def result(store, task, state, **details):
    store.event(task.id, "performance_state", {"state": state, **details})
    return {"run_id": task.id, "state": state, **details}


def record_benchmark(task, store, config):
    registry = registry_for(task, config)
    report = Benchmarker(task, registry.checks, config).run()
    store.event(task.id, "performance_benchmark", report)
    return report


async def optimize_task(task, client, store, config, registry_factory=registry_for, benchmark_factory=Benchmarker):
    accepted = store.events(task.id, "accepted")
    if not accepted or store.run(task.id)["state"] != "accepted":
        raise ValueError("performance continuation requires an accepted port; resume its behavior run first")
    store.repair_transcript(task.id)
    stages = store.events(task.id, "performance_stage")
    integration, task_git = Git(ROOT), Git(task.root)

    def transition(phase, round_, feedback=None, **fields):
        nonlocal stage
        stage = {**stage, "phase": phase, "round": round_, "feedback": feedback, **fields}
        store.event(task.id, "performance_stage", stage)

    if stages:
        stage = stages[-1]["payload"]
        if stage["policy"] != config["performance"] or stage["benchmark_hash"] != benchmark_hash():
            raise ValueError("performance policy or benchmark changed; resume with the original measurement definition")
    else:
        if not integration.clean() or not task_git.clean():
            raise RuntimeError("commit controller changes before starting performance continuation")
        if task_git.head() != accepted[-1]["payload"]["checkpoint"]:
            raise RuntimeError("existing task checkpoint differs from accepted receipt")
        if any(not (ROOT / p).is_file() or (ROOT / p).read_bytes() != (task.root / p).read_bytes() for p in task.outputs):
            raise RuntimeError("integration outputs differ from the accepted task checkpoint")
        stage = {"task_start": task_git.head(), "integration_base": integration.head(),
                 "policy": config["performance"], "benchmark_hash": benchmark_hash()}
        transition("baseline", 0)
    budget = Budget.restore(config["limits"], store.events(task.id))

    def registry(reviewer=False):
        reg = registry_factory(task, config, reviewer=reviewer)
        if reg.checks is not None:
            reg.checks.release = True
        reg.benchmarker = benchmark_factory(task, reg.checks, config)
        return reg

    def feedback_or_exhaust(feedback):
        if stage["round"] + 1 >= config["performance"]["max_rounds"]:
            transition("exhausted", stage["round"], feedback)
            return False
        transition("agent", stage["round"] + 1, feedback)
        return True

    while True:
        phase, round_ = stage["phase"], stage["round"]
        if phase in ("done", "exhausted"):
            state = "performance_accepted" if phase == "done" else "performance_exhausted"
            if phase == "done":
                receipt = store.events(task.id, "performance_accepted")[-1]["payload"]
                comparison = store.events(task.id, "performance_comparison")[-1]["payload"]
                return result(store, task, state, commit=receipt["commit"],
                              geomean_speedup=comparison["geomean_speedup"], ci95=comparison["ci95"])
            return result(store, task, state, feedback=stage.get("feedback"))
        if phase == "baseline":
            measured = store.events(task.id, "performance_benchmark")
            baseline = measured[-1]["payload"] if measured else None
            if (not baseline or baseline.get("fingerprint") != source_fingerprint(task) or not baseline.get("passed")
                    or baseline.get("benchmark_hash") != benchmark_hash()
                    or baseline.get("settings") != {k: config["performance"][k] for k in ("samples", "sample_seconds")}):
                baseline = await asyncio.to_thread(registry().benchmarker.run)
            if not baseline["passed"]:
                return result(store, task, "performance_blocked", error="baseline behavior verification failed")
            store.event(task.id, "performance_baseline", baseline)
            transition("agent", round_)
        elif phase == "agent":
            baseline = store.events(task.id, "performance_baseline")[-1]["payload"]
            prompt = json.dumps({"module": task.module, "outputs": task.outputs, "mapped_tests": task.mapped_tests,
                "original_source": (task.root / "runs/bundle/source.py").read_text(),
                "current_files": {p: (task.root / p).read_text() for p in task.outputs},
                "baseline": summary(baseline), "feedback": stage.get("feedback"),
                "policy": config["performance"], "instruction": "Improve this existing port without behavior changes. The baseline is the accepted Rust port, with upstream comparison included."})
            outcome = await run_agent(client, registry(), store, task.id, f"performance-{round_}",
                system_for(task, "performance"), prompt, config["models"]["performance"], config, budget)
            if outcome.status != "submitted" or outcome.result["status"] != "done":
                return result(store, task, "performance_blocked", outcome=outcome.__dict__)
            transition("measure", round_)
        elif phase == "measure":
            try:
                candidate = await asyncio.to_thread(registry().benchmarker.run)
            except (ValueError, RuntimeError) as error:
                # A parity mismatch or failed fixed worker is candidate
                # feedback, not a reason to abandon the existing task.
                candidate = {"passed": False, "fingerprint": source_fingerprint(task),
                             "behavior": {"benchmark_error": str(error)[:3000]}}
            store.event(task.id, "performance_candidate", {"round": round_, "report": candidate})
            if not candidate["passed"]:
                if not feedback_or_exhaust({"behavior_failure": candidate}):
                    continue
            else:
                baseline = store.events(task.id, "performance_baseline")[-1]["payload"]
                comparison = compare(baseline, candidate, config["performance"])
                store.event(task.id, "performance_comparison", {"round": round_, **comparison})
                if comparison["passed"]:
                    transition("review", round_, fingerprint=candidate["fingerprint"])
                elif not feedback_or_exhaust({"comparison": comparison, "candidate": summary(candidate)}):
                    continue
        elif phase == "review":
            if source_fingerprint(task) != stage["fingerprint"]:
                raise RuntimeError("performance candidate changed after measurement")
            verification = json.loads((task.root / "runs/bundle/verification.json").read_text())
            evidence = {"port": json.loads(reviewer_prompt(task, verification)),
                        "optimization_diff": task_git._run("diff", stage["task_start"], "--", *task.outputs),
                        "baseline": summary(store.events(task.id, "performance_baseline")[-1]["payload"]),
                        "candidate": summary(store.events(task.id, "performance_candidate")[-1]["payload"]["report"]),
                        "performance": store.events(task.id, "performance_comparison")[-1]["payload"],
                        "instruction": "Audit the optimization, including exact-type fast paths and all fallback semantics. Approval requires behavior parity and passing performance evidence."}
            outcome = await run_agent(client, registry(reviewer=True), store, task.id, f"performance-reviewer-{round_}",
                system_for(task, "reviewer"), json.dumps(evidence), config["models"]["reviewer"], config, budget)
            if outcome.status != "submitted":
                return result(store, task, "performance_blocked", outcome=outcome.__dict__)
            store.event(task.id, "performance_review", {"round": round_, "review": outcome.result})
            if outcome.result["verdict"] == "approve":
                transition("accept", round_)
            else:
                feedback_or_exhaust({"review": outcome.result})
        elif phase == "accept":
            if source_fingerprint(task) != stage["fingerprint"]:
                raise RuntimeError("performance candidate changed after reviewer approval")
            changed = task_git.changed(stage["task_start"])
            if set(changed) - set(task.outputs):
                raise RuntimeError("unexpected files in performance delta")
            task_git.commit_outputs(changed, f"Verified performance output ({task.id})")
            expected = f"Optimize module ({task.id})"
            if (integration._run("log", "-1", "--format=%s") == expected and integration.clean() and
                    integration._run("rev-parse", "HEAD^") == stage["integration_base"] and
                    all((ROOT / p).read_bytes() == (task.root / p).read_bytes() for p in task.outputs)):
                sha = integration.head()
            else:
                sha = integration.accept_performance(task_git, stage["task_start"], stage["integration_base"], task.id, task.outputs)
            store.event(task.id, "performance_accepted", {"commit": sha, "checkpoint": task_git.head(),
                                                          "fingerprint": stage["fingerprint"]})
            transition("done", round_)
        else:
            raise ValueError("unknown performance phase")
