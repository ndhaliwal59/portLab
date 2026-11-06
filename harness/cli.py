"""Mac-first Python-to-Rust acceleration harness. Live API calls require --live explicitly."""
import argparse
import asyncio
import json
from pathlib import Path
from .config import load_config
from .runtime import ROOT


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--config", type=Path)
    commands = cli.add_subparsers(dest="command", required=True)
    for name in ("baseline", "analyze", "doctor", "report"):
        commands.add_parser(name)
    prepare = commands.add_parser("prepare", help="pin a Python library source into an isolated project")
    prepare.add_argument("target", help="PyPI name, HTTPS source archive URL, or local source directory")
    prepare.add_argument("--version")
    prepare.add_argument("--workload", type=Path, help="optional JSON public-API workload manifest")
    profile = commands.add_parser("profile-project", help="run baseline tests and discover project hotspots offline")
    profile.add_argument("project_id")
    approve = commands.add_parser("approve-guide", help="record human review of the exact current guide")
    approve.add_argument("--reviewer", required=True)
    approve.add_argument("--project", help="approve one pinned library project's generated guide")
    accelerate = commands.add_parser("accelerate", help="research and optimize an approved library")
    accelerate.add_argument("project_id")
    accelerate.add_argument("--resume", metavar="RUN_ID")
    accelerate.add_argument("--live", action="store_true")
    port = commands.add_parser("port", help="Port a module or one pure function (module:function)")
    port.add_argument("module", nargs="?", help="API module, optionally followed by :function")
    port.add_argument("--resume", metavar="RUN_ID")
    port.add_argument("--live", action="store_true")
    for name in ("verify", "review", "benchmark", "optimize"):
        command = commands.add_parser(name)
        command.add_argument("run_id")
        if name in ("review", "optimize"):
            command.add_argument("--live", action="store_true")
    return cli


async def live(args, config, store):
    from .llm import AnthropicClient
    from .task import Task
    from .workflow import create_run, execute_task, independent_review, live_preflight
    if not args.live:
        raise ValueError("no API calls made: port/review/optimize/accelerate requires an explicit --live")
    if args.command == "accelerate":
        from .projects import live_preflight_project
        from .project_workflow import create_project_run, execute_project_run
        spec = live_preflight_project(args.project_id, ROOT)
        if args.resume:
            run = store.run(args.resume)
            if run["metadata"].get("project_id") != spec.id:
                raise ValueError("resume project does not match the persisted optimization run")
            run_id = args.resume
        else:
            run_id = create_project_run(spec, store)
        client = AnthropicClient(config["limits"]["api_timeout"], base_url=config["api"]["base_url"])
        try:
            return await execute_project_run(spec, run_id, client, store, config)
        finally:
            await client.close()
    if args.command == "port":
        if args.resume:
            task = Task.restore(store.run(args.resume)["metadata"])
            if args.module and args.module != task.module:
                raise ValueError("resume module does not match the persisted task")
        elif args.module:
            task = create_run(ROOT, args.module, store)
        else:
            raise ValueError("provide a module or --resume RUN_ID")
    else:
        task = Task.restore(store.run(args.run_id)["metadata"])
    live_preflight(ROOT)
    client = AnthropicClient(config["limits"]["api_timeout"], base_url=config["api"]["base_url"])
    try:
        if args.command == "port":
            return await execute_task(task, client, store, config)
        if args.command == "optimize":
            from .performance_workflow import optimize_task
            return await optimize_task(task, client, store, config)
        outcome = await independent_review(task, client, store, config)
        return outcome.__dict__
    finally:
        await client.close()


def main(argv=None):
    args = parser().parse_args(argv)
    store = None
    try:
        config = load_config(args.config)
        if args.command == "baseline":
            from .runtime import baseline
            result = baseline()
            ok = result["command"]["returncode"] == 0
        elif args.command == "analyze":
            from .analysis.run import analyze
            result, ok = analyze(), True
        elif args.command == "doctor":
            from .doctor import doctor
            result = doctor()
            ok = result["passed"]
        elif args.command == "approve-guide":
            if args.project:
                from .projects import approve_project_guide
                result, ok = approve_project_guide(args.project, args.reviewer, ROOT), True
            else:
                from .workflow import approve_guide
                result, ok = approve_guide(ROOT, args.reviewer), True
        elif args.command == "prepare":
            from .projects import prepare_project
            spec = prepare_project(args.target, version=args.version, workload=args.workload, root=ROOT)
            result, ok = {"project": spec.metadata(), "next": [
                f".venv/bin/python -m harness.cli approve-guide --project {spec.id} --reviewer 'Name'",
                f".venv/bin/python -m harness.cli profile-project {spec.id}",
                f".venv/bin/python -m harness.cli accelerate {spec.id} --live"]}, True
        elif args.command == "profile-project":
            from .projects import load_project
            from .project_workflow import profile_project
            result = profile_project(load_project(args.project_id, ROOT), config)
            ok = result["passed"]
        else:
            from .store import Store
            store = Store(ROOT / "runs")
            if args.command == "report":
                from .report import report
                result, ok = report(store), True
            elif args.command == "accelerate":
                result = asyncio.run(live(args, config, store))
                ok = result.get("state") in ("no_worthwhile_hotspot", "completed", "research_ready",
                                               "pilot_worker_complete")
            elif args.command == "verify":
                from .task import Task
                from .workflow import registry_for
                task = Task.restore(store.run(args.run_id)["metadata"])
                checks = registry_for(task, config).checks
                from .verify import Verifier
                verifier = Verifier(task, checks)
                result = verifier.run()
                ok = result["passed"]
            elif args.command == "benchmark":
                from .task import Task
                from .performance_workflow import record_benchmark
                task = Task.restore(store.run(args.run_id)["metadata"])
                result = record_benchmark(task, store, config)
                ok = result["passed"]
            else:
                result = asyncio.run(live(args, config, store))
                ok = result.get("state") in ("accepted", "performance_accepted") or (result.get("result") or {}).get("verdict") == "approve"
        print(json.dumps(result, indent=2))
        return 0 if ok else 1
    except (ValueError, RuntimeError, OSError) as error:
        print(json.dumps({"error": str(error)}))
        return 2
    finally:
        if store:
            store.close()


if __name__ == "__main__":
    raise SystemExit(main())
