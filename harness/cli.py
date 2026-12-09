"""Single-worker library acceleration harness. `init LIBRARY` starts one VM controller."""
import argparse
import asyncio
import json
import os
from pathlib import Path
from .config import load_config
from .runtime import ROOT, load_local_env


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--config", type=Path)
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("report")
    download = commands.add_parser("download-logs", help="download and verify a finished run's database logs")
    download.add_argument("job_id")
    download.add_argument("--output", type=Path)
    init = commands.add_parser("init", help="start one library on a droplet; the VM controller deletes it")
    init.add_argument("library", help="PyPI library name")
    init.add_argument("--version", help="pin a version; omit to use the current PyPI release")
    init.add_argument("--test-profile", help="select a supported upstream test dependency profile")
    init.add_argument("--adapter", type=Path,
                      help="reviewed declarative project/test configuration for this release")
    init.add_argument("--target-workload", type=Path,
                      help="add direct public-API benchmark targets alongside the broad mix")
    init.add_argument("--stop-after-discovery", action="store_true",
                      help="tear down after operation-task discovery")
    test_discovery = commands.add_parser(
        "test-discovery",
        help="download a library into a temp checkout, run discovery, delete the checkout, and keep the output")
    test_discovery.add_argument("library", help="PyPI library name")
    test_discovery.add_argument("--version", help="pin a version; omit to use the current PyPI release")
    test_discovery.add_argument("--adapter", type=Path,
                                help="declarative adapter/dependency profile for discovery intake")
    test_discovery.add_argument("--test-profile", help="select a pinned inferred test dependency profile")
    test_discovery.add_argument("--workload", type=Path,
                                help="include cases from a declarative public-API workload manifest")
    test_discovery.add_argument("--output", type=Path,
                                help="file that keeps the discovery output; default runs/discovery/<library>-<version>.json")
    exported_profile = commands.add_parser("export-test-profile",
        help="print a reusable adapter locked to a collected accepted run's test dependencies")
    exported_profile.add_argument("collected", type=Path, help="accepted run's collected directory")
    prepare = commands.add_parser("prepare", help="pin a Python library source into an isolated project")
    prepare.add_argument("target", help="PyPI name, HTTPS source archive URL, or local source directory")
    prepare.add_argument("--version")
    prepare.add_argument("--subdirectory")
    prepare.add_argument("--test-profile")
    prepare.add_argument("--workload", type=Path, help="optional JSON public-API workload manifest")
    prepare.add_argument("--adapter", type=Path, help="optional validated project adapter JSON")
    prepare.add_argument("--resolve-dependencies", action="store_true",
                         help="resolve project build, runtime, and test wheels in the trusted controller")
    configure = commands.add_parser("configure-project", help="review or upgrade a prepared project's adapter configuration")
    configure.add_argument("project_id")
    configure.add_argument("--subdirectory")
    configure.add_argument("--test-profile")
    configure.add_argument("--workload", type=Path,
                           help="freeze or replace a declarative public-API workload manifest")
    configure.add_argument("--resolve-dependencies", action="store_true")
    configure.add_argument("--adapter", type=Path, help="adapter JSON override; omit to infer from the pinned source")
    profile = commands.add_parser("profile-project", help="run baseline tests and discover project hotspots offline")
    profile.add_argument("project_id")
    baseline_project = commands.add_parser("baseline-project", help="build and test a pinned library wheel offline")
    baseline_project.add_argument("project_id")
    accelerate = commands.add_parser("accelerate", help="research and speed up a prepared library")
    accelerate.add_argument("project_id")
    accelerate.add_argument("--resume", metavar="RUN_ID")
    accelerate.add_argument("--live", action="store_true")
    for name in ("verify", "benchmark"):
        command = commands.add_parser(name)
        command.add_argument("run_id")
    cloud = commands.add_parser("cloud", help="run one library project on a DigitalOcean droplet")
    cloud_commands = cloud.add_subparsers(dest="cloud_command", required=True)
    cloud_run = cloud_commands.add_parser("run", help="provision and prepare one isolated droplet job")
    cloud_run.add_argument("target", help="PyPI name or HTTPS source archive URL")
    cloud_run.add_argument("--version")
    cloud_run.add_argument("--workload", type=Path)
    cloud_run.add_argument("--adapter", type=Path)
    cloud_run.add_argument("--test-profile",
                           help="select an inferred upstream test dependency profile")
    cloud_run.add_argument("--worker-config", type=Path,
                           help="validated TOML worker config to pin and transfer to the remote job")
    cloud_run.add_argument("--live", action="store_true", help="allow live model calls for this droplet job")
    cloud_run.add_argument("--dry-run", action="store_true", help="show settings without creating resources")
    cloud_run.add_argument("--region", default="nyc3")
    cloud_run.add_argument("--size", default="s-4vcpu-8gb")
    cloud_run.add_argument("--image", default="ubuntu-24-04-x64")
    cloud_bake = cloud_commands.add_parser("bake", help="reuse a verified image in a region or build one if needed")
    cloud_bake.add_argument("--region", default="nyc3")
    cloud_bake.add_argument("--size", default="s-4vcpu-8gb")
    cloud_bake.add_argument("--rebuild", action="store_true", help="build a fresh image even when a matching image exists")
    for name in ("status", "resume", "collect", "destroy", "sync-vm-log", "follow"):
        command = cloud_commands.add_parser(name)
        command.add_argument("job_id")
        if name == "status":
            command.add_argument("--refresh", action="store_true")
        elif name == "resume":
            command.add_argument("--live", action="store_true")
            command.add_argument("--repair-reason", help="continue a stopped cumulative candidate with the current harness; preserve history and reverify")
            command.add_argument("--candidate-checkpoint", help="restore granted outputs from this saved checkpoint through new controller commits; requires --repair-reason")
            command.add_argument("--candidate-edits", help="JSON file with explicit, source-hashed repairs to archived granted outputs; requires --repair-reason")
            command.add_argument("--fork-failed-checkpoint", action="store_true", help="branch an explicit repair from a preserved failed ancestor while retaining its previous child")
            command.add_argument("--repair-attempts", type=int, help="explicitly extend the non-review repair allowance on a saved run; spent attempts remain charged")
    dashboard = commands.add_parser("dashboard", help="read-only run history and local backfill")
    dashboard_commands = dashboard.add_subparsers(dest="dashboard_command", required=True)
    export = dashboard_commands.add_parser("export", help="write one local RunView JSON document")
    export.add_argument("job_id")
    export.add_argument("--out", type=Path, default=Path("run.json"))
    export.add_argument("--root", type=Path, default=Path("runs/cloud"))
    serve_command = dashboard_commands.add_parser("serve", help="serve the read-only dashboard API")
    serve_command.add_argument("--port", type=int, default=8787)
    serve_command.add_argument("--host", default="127.0.0.1")
    serve_command.add_argument("--static", type=Path, default=Path("dashboard/dist"))
    serve_command.add_argument("--release-root", type=Path,
                               help="serve downloaded benchmark release evidence instead of Postgres")
    backfill_command = dashboard_commands.add_parser("backfill", help="upload collected runs idempotently")
    backfill_command.add_argument("--root", type=Path, default=Path("runs/cloud"))
    backfill_command.add_argument("--job")
    return cli


async def live(args, config, store):
    from .llm import AnthropicClient
    from .projects import live_preflight_project
    from .project_workflow import create_project_run, execute_project_run, finished_acceleration_result
    if not args.live:
        raise ValueError("no API calls made: accelerate requires an explicit --live")
    spec = live_preflight_project(args.project_id, ROOT)
    finished = finished_acceleration_result(spec, store, args.resume)
    if finished:
        return finished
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


def main(argv=None, *, raise_errors=False):
    args = parser().parse_args(argv)
    store = None
    try:
        load_local_env()
        config = load_config(args.config)
        if args.command in {"init", "accelerate"}:
            import sys
            for warning in config.get("policy_warnings", []):
                print("portlab: " + warning, file=sys.stderr)
        if args.command == "download-logs":
            from .logstore import download_finished_run
            result = download_finished_run(args.job_id, args.output or
                ROOT / "runs" / "cloud" / args.job_id / "database-logs")
            ok = result.get('archive_status') != 'incomplete' and not result.get('missing_evidence')
            from . import cloud as cloud_backend
            job_path = ROOT / 'runs/cloud' / args.job_id / 'job.json'
            if job_path.is_file():
                with cloud_backend._local_lock(ROOT, blocking=True):
                    saved = cloud_backend.load_job(args.job_id, ROOT)
                    saved['archive_status'] = result.get('archive_status', 'unverified')
                    saved['archive_verified'] = result.get('archive_status') == 'complete'
                    saved['archive_download'] = result.get('destination')
                    cloud_backend._atomic_json(job_path, saved)
        elif args.command == "init":
            from . import cloud as cloud_backend
            cloud_settings = config.get("cloud") or {}
            settings = {key: cloud_settings[key] for key in ("region", "size", "image")
                        if isinstance(cloud_settings.get(key), str) and cloud_settings.get(key)}
            result = cloud_backend.init(args.library, version=args.version,
                                         adapter=args.adapter,
                                         test_profile=args.test_profile,
                                         settings=settings or None,
                                         **({"worker_config": args.config} if args.config else {}),
                                         **({"target_workload": args.target_workload} if args.target_workload else {}),
                                         stop_after_discovery=args.stop_after_discovery)
            ok = result.get("status") in {"controller_started", "destroyed"} or (
                result.get("workflow_status") == "discovery_complete")
        elif args.command == "test-discovery":
            from .project_workflow import run_local_discovery
            result = run_local_discovery(args.library, version=args.version, output=args.output,
                config=config,
                **({"adapter": args.adapter} if args.adapter else {}),
                **({"test_profile": args.test_profile} if args.test_profile else {}),
                **({"workload": args.workload} if args.workload else {}))
            ok = result.get("state") == "discovery_complete"
        elif args.command == "export-test-profile":
            from .projects import export_test_profile
            result, ok = export_test_profile(args.collected), True
        elif args.command == "prepare":
            from .projects import prepare_project, intake_summary
            spec = prepare_project(args.target, version=args.version, workload=args.workload,
                                   adapter=args.adapter, root=ROOT, subdirectory=args.subdirectory, test_profile=args.test_profile)
            if args.resolve_dependencies:
                from .projects import resolve_project_environment
                spec = resolve_project_environment(spec.id, ROOT)
            result, ok = {"project": spec.metadata(), "intake": intake_summary(spec), "next": [
                *([] if spec.environment_lock else
                  [f".venv/bin/python -m harness.cli configure-project {spec.id} --resolve-dependencies"]),
                f".venv/bin/python -m harness.cli baseline-project {spec.id}",
                f".venv/bin/python -m harness.cli profile-project {spec.id}",
                f".venv/bin/python -m harness.cli init {spec.name}"]}, True
        elif args.command == "configure-project":
            from .projects import configure_project, intake_summary
            spec = configure_project(args.project_id, args.adapter, ROOT, subdirectory=args.subdirectory,
                test_profile=args.test_profile, resolve_dependencies=args.resolve_dependencies,
                workload=args.workload)
            result, ok = {"project": spec.metadata(), "intake": intake_summary(spec), "approval_invalidated": True,
                          "next": f".venv/bin/python -m harness.cli init {spec.name}"}, True
        elif args.command == "profile-project":
            from .projects import load_project
            from .project_workflow import profile_project
            result = profile_project(load_project(args.project_id, ROOT), config)
            ok = result["passed"]
        elif args.command == "baseline-project":
            from .projects import load_project
            from .project_workflow import baseline_project
            result = baseline_project(load_project(args.project_id, ROOT), config)
            ok = result["result"].get("passed", False)
        elif args.command == "cloud":
            from . import cloud as cloud_backend
            if args.cloud_command == "bake":
                result = cloud_backend.bake(region=args.region, size=args.size, rebuild=args.rebuild)
                ok = bool(result.get("image"))
            elif args.cloud_command == "run":
                result = cloud_backend.run(args.target, version=args.version,
                    workload=args.workload, adapter=args.adapter, worker_config=args.worker_config,
                    test_profile=args.test_profile,
                    live=args.live,
                    dry_run=args.dry_run, settings={"region": args.region,
                                                    "size": args.size, "image": args.image})
                ok = True
            elif args.cloud_command == "status":
                result = cloud_backend.status(args.job_id, refresh=args.refresh)
                ok = True
            elif args.cloud_command == "sync-vm-log":
                result = cloud_backend.sync_vm_log(args.job_id)
                ok = True
            elif args.cloud_command == "follow":
                result = cloud_backend.follow(args.job_id)
                ok = result.get("status") in {"controller_started", "destroyed"}
            elif args.cloud_command == "resume":
                result = cloud_backend.resume(args.job_id, live=args.live, repair_reason=args.repair_reason,
                                              candidate_checkpoint=args.candidate_checkpoint,
                                              repair_attempts=args.repair_attempts,
                                              candidate_edits=(json.loads(Path(args.candidate_edits).read_text())
                                                               if args.candidate_edits else None),
                                              fork_failed_checkpoint=args.fork_failed_checkpoint)
                ok = True
            elif args.cloud_command == "collect":
                result = cloud_backend.collect(args.job_id)
                ok = True
            else:
                result = cloud_backend.destroy(args.job_id)
                ok = True
        elif args.command == "dashboard":
            from .backfill import backfill, export_run
            if args.dashboard_command == "export":
                result, ok = export_run(args.job_id, root=args.root, out=args.out), True
            elif args.dashboard_command == "backfill":
                result = backfill(root=args.root, job_id=args.job)
                ok = not result.get("skipped")
            else:
                from .dashboard import PostgresSource, ReleaseSource, serve
                from .logstore import database_url_from_credentials
                if args.release_root is not None:
                    source = ReleaseSource(args.release_root)
                else:
                    url = os.environ.get("DATABASE_URL", "") or database_url_from_credentials()
                    source = PostgresSource(url)
                server = serve(host=args.host, port=args.port,
                               source=source, static_dir=args.static)
                print(json.dumps({"listening": f"http://{args.host}:{args.port}"}))
                try:
                    server.serve_forever()
                finally:
                    source.close()
                result, ok = {"status": "stopped"}, True
        else:
            from .store import Store
            store = Store(ROOT / "runs")
            if args.command == "report":
                from .report import report
                result, ok = report(store), True
            elif args.command == "accelerate":
                result = asyncio.run(live(args, config, store))
                ok = result.get("state") in ("no_worthwhile_hotspot", "ranked_search_exhausted",
                                               "search_exhausted", "completed", "research_ready", "accepted")
            elif args.command == "verify":
                metadata = store.run(args.run_id)["metadata"]
                if not metadata.get("project_id"):
                    raise ValueError("verify applies to a library acceleration run")
                from .projects import load_project
                from .project_workflow import verify_project_run
                result = verify_project_run(load_project(metadata["project_id"], ROOT),
                                             args.run_id, store, config)
                ok = result["passed"]
            else:
                metadata = store.run(args.run_id)["metadata"]
                if not metadata.get("project_id"):
                    raise ValueError("benchmark applies to a library acceleration run")
                from .projects import load_project
                from .project_workflow import benchmark_project_run
                result = benchmark_project_run(load_project(metadata["project_id"], ROOT),
                                                args.run_id, store, config)
                ok = result["passed"]
        print(json.dumps(result, indent=2))
        return 0 if ok else 1
    except (ValueError, RuntimeError, OSError) as error:
        if raise_errors:
            raise
        print(json.dumps({"error": str(error), **({"blocker": error.blocker} if hasattr(error, "blocker") else {})}))
        return 2
    finally:
        if store:
            store.close()


if __name__ == "__main__":
    raise SystemExit(main())
