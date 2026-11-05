"""Mac-only porting harness. Live API calls require --live explicitly."""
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
    approve = commands.add_parser("approve-guide", help="record human review of the exact current guide")
    approve.add_argument("--reviewer", required=True)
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
    from .workflow import create_run, execute_task, independent_review, live_preflight_task
    if not args.live:
        raise ValueError("no API calls made: port/review/optimize requires an explicit --live")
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
    live_preflight_task(ROOT, task.project)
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
            from .workflow import approve_guide
            result, ok = approve_guide(ROOT, args.reviewer), True
        else:
            from .store import Store
            store = Store(ROOT / "runs")
            if args.command == "report":
                from .report import report
                result, ok = report(store), True
            elif args.command == "verify":
                from .task import Task
                from .workflow import registry_for
                task = Task.restore(store.run(args.run_id)["metadata"])
                checks = registry_for(task, config).checks
                if task.project == "sqlparse":
                    from .sqlparse_harness import SqlparseVerifier
                    verifier = SqlparseVerifier(task, checks)
                else:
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
