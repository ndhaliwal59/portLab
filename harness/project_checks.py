"""Build, installed-wheel verification, and native evidence checks for project runs."""
from __future__ import annotations

import hashlib
import json
import os
import platform
import time
from dataclasses import replace
from pathlib import Path
import shutil

from .project_analysis import (
    execute_workloads,
    execute_paired_workloads,
    PROJECT_PAIRED_PROCESS_SAMPLES,
    PROJECT_SEARCH_PROCESS_SAMPLES,
    PROJECT_SEARCH_TIMING_BATCHES,
    PROJECT_FINAL_TIMING_BATCHES,
    paired_compare,
    summarize_performance,
    workload_hash,
)
from .runtime import ROOT, dump
from .sandbox import sandbox_for
from .project_adapter import toolchain_for
from .project_package import (
    canonicalize_wheel_archive,
    install_public_wheel,
    install_wheel,
    merge_native_wheel,
    prepare_workspace,
    installed_site_hash,
    wheel_content_sha256,
)
from .project_build import (
    BuildBlocker,
    build_source_wheel,
    check_system_requirements,
    locked_wheels,
    project_env,
)
from .project_tests import run_project_tests, staged_pytest_node_ids
from .runlog import metrics_snapshot
from .source_identity import PROFILE_EVIDENCE_VERSION, python_identity
from . import project_writer


def _candidate_output_fingerprint(task_root):
    """Hash worker-owned source and native outputs for wheel/test freshness."""
    task_root = Path(task_root)
    project = json.loads((task_root / "project.json").read_text())
    contract = project.get("contract") or {}
    worker = contract.get("worker", {})
    candidate = task_root / "candidate"
    if candidate.is_symlink() or not candidate.is_dir():
        raise ValueError("candidate build inputs are missing or unsafe")
    imports = contract.get("imports", {})
    import_root = Path(imports.get("root", "."))
    if import_root.is_absolute() or ".." in import_root.parts:
        raise ValueError("worker import root escapes the candidate tree")
    selected = set()
    source_files = imports.get("source_files", []) if imports.get("layout") == "single-module" else []
    source_paths = ([Path(relative) for relative in source_files] if source_files else
                    [import_root / relative for relative in worker.get("source_roots", [])])
    for relative in source_paths:
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("worker source root escapes the candidate tree")
        source = candidate / relative
        # Older contracts may only record the import name as a worker root.
        if not source_files and not source.exists() and source.with_suffix(".py").is_file():
            source = source.with_suffix(".py")
        if source.is_symlink() or not (source.is_file() or (not source_files and source.is_dir())):
            raise ValueError("worker source root is missing or unsafe")
    for relative in worker.get("native_outputs", []):
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("worker native output escapes the candidate tree")
        output = task_root / path
        if output.is_symlink() or not output.is_file():
            raise ValueError("worker native output is missing or unsafe")
        selected.add(output)
    # The source wheel backend and native crate can read helpers, data, and
    # build inputs beyond the adapter's initial source and native file lists.
    for directory, subdirs, files in os.walk(candidate):
        parent = Path(directory)
        subdirs[:] = [name for name in subdirs if name not in {"__pycache__", ".git"}
                      and not (parent == candidate / "native" and name == "target")]
        for name in (*subdirs, *files):
            path = parent / name
            if path.is_symlink():
                raise ValueError("candidate build inputs contain a symlink")
            if path.is_file() and path.suffix != ".pyc":
                selected.add(path)
    digest = hashlib.sha256()
    for path in sorted(selected):
        relative = path.relative_to(candidate).as_posix().encode()
        content = path.read_bytes()
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def _retained_wheel_rebuild_equivalence(search_wheel, rebuilt_wheel, search_wheel_sha256,
                                        search_site_sha256, rebuilt_site_sha256):
    """Prove a reproducible rebuild despite ZIP-only metadata differences."""
    search_wheel, rebuilt_wheel = Path(search_wheel), Path(rebuilt_wheel)
    if (search_wheel.is_symlink() or rebuilt_wheel.is_symlink() or
            not search_wheel.is_file() or not rebuilt_wheel.is_file()):
        return None
    actual_search_sha256 = hashlib.sha256(search_wheel.read_bytes()).hexdigest()
    if actual_search_sha256 != search_wheel_sha256:
        return None
    if not search_site_sha256 or not rebuilt_site_sha256:
        return None
    search_content_sha256 = wheel_content_sha256(search_wheel)
    rebuilt_content_sha256 = wheel_content_sha256(rebuilt_wheel)
    if search_content_sha256 != rebuilt_content_sha256:
        return None
    return {"method": "wheel-member-content-sha256-with-both-installation-receipts",
            "search_wheel_sha256": actual_search_sha256,
            "rebuilt_wheel_sha256": hashlib.sha256(rebuilt_wheel.read_bytes()).hexdigest(),
            "wheel_content_sha256": search_content_sha256,
            "search_installed_site_sha256": search_site_sha256,
            "rebuilt_installed_site_sha256": rebuilt_site_sha256,
            "installed_site_sha256_equal": search_site_sha256 == rebuilt_site_sha256,
            "site_difference_scope": (None if search_site_sha256 == rebuilt_site_sha256 else
                "the rebuilt wheel has the same member names and bytes; the standard installer records the changed archive hash in direct_url.json")}


def _benchmark_runner_hash():
    digest = hashlib.sha256()
    for name in ("project_benchmark.py", "workload_operations.py"):
        digest.update(name.encode())
        digest.update(Path(__file__).with_name(name).read_bytes())
    return digest.hexdigest()


def _import_verification_error(result, artifact=None):
    """Keep the isolated interpreter's actual failure visible to the worker."""
    detail = result.output.strip()
    status = f"exit={result.returncode}, timed_out={result.timed_out}"
    if detail:
        if len(detail) > 1500:
            detail = detail[:500] + "\n[...snip...]\n" + detail[-1000:]
        status += f"; output: {detail}"
    if artifact:
        status += f"; diagnostic artifact: {artifact}"
    return "installed wheel extension failed isolated import verification (" + status + ")"


class ProjectChecks:
    """Registered command templates for the configured Mac PyO3 adapter."""

    def __init__(self, root, sandbox, mapped_tests, timeout, output_chars, benchmark=None,
                 test_dependencies=None, project_artifacts=None, smoke=None, validate_result=None,
                 approved_node_ids=()):
        self.root, self.sandbox = Path(root), sandbox
        self.mapped_tests = set(mapped_tests)
        self.timeout, self.output_chars = timeout, output_chars
        self.benchmark = benchmark
        self.smoke = smoke
        self.validate_result = validate_result
        self.supports_benchmark = benchmark is not None
        self.installed_site = None
        self.final_wheel = None
        self.wheel_receipt = None
        self.candidate_fingerprint = None
        self.test_dependencies = Path(test_dependencies) if test_dependencies else None
        self.project_artifacts = Path(project_artifacts) if project_artifacts else None
        self.approved_node_ids = set(approved_node_ids)
        self._receipts = {}
        self._wheel_key = None

    def ensure_wheel(self):
        """Reuse an intact build for unchanged sources across tests and timing."""
        if self._wheel_key is not None:
            return self.run("wheel")
        if (self.wheel_receipt is None or self.candidate_fingerprint !=
                _candidate_output_fingerprint(self.root)):
            return self.run("wheel")
        self._verify_wheel()
        return self.wheel_receipt

    def _verify_wheel(self):
        installation = self.wheel_receipt.get("installation", {})
        if (self.final_wheel is None or not self.final_wheel.is_file() or
                hashlib.sha256(self.final_wheel.read_bytes()).hexdigest() !=
                self.wheel_receipt.get("final_wheel_sha256") or
                self.installed_site is None or not self.installed_site.is_dir() or
                installed_site_hash(self.installed_site) != installation.get("site_sha256")):
            raise ValueError("candidate wheel or installation changed after its verified build")

    @staticmethod
    def _source_test_path(value):
        """Normalize an approved selector to a project-root relative path."""
        path = Path(value)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("mapped test selector is not a safe project-relative path")
        if path.parts and path.parts[0] == "candidate":
            path = path.relative_to("candidate")
        return path.as_posix()

    def run(self, command_id, selector=None, selectors=None, test_ids=None):
        started = time.perf_counter()
        key = None
        project = self.root / "project.json"
        if command_id in {"check", "clippy", "wheel", "mapped_tests", "smoke"} and project.is_file():
            source = _candidate_output_fingerprint(self.root)
            toolchain = toolchain_for(ROOT, self.sandbox.scratch)
            wheel_hash = None
            if (command_id in {"mapped_tests", "smoke"} and self.wheel_receipt and
                    self.candidate_fingerprint == source):
                self._verify_wheel()
                wheel_hash = self.wheel_receipt["final_wheel_sha256"]
            key = (command_id, source, hashlib.sha256(project.read_bytes()).hexdigest(),
                   tuple(sorted(vars(toolchain).items())), self.timeout, selector,
                   tuple(selectors) if selectors is not None else None,
                   tuple(test_ids) if test_ids is not None else None, wheel_hash)
            if command_id == "mapped_tests":
                key += (tuple(sorted(self.mapped_tests)), tuple(sorted(self.approved_node_ids)))
            if command_id == "wheel" and key == self._wheel_key:
                self._verify_wheel()
                if self.project_artifacts is not None:
                    locked_wheels(self.root, self.project_artifacts, group="build")
                    locked_wheels(self.root, self.project_artifacts, group="execution")
                return {**self.wheel_receipt, "reused": True}
            if key in self._receipts:
                if command_id == "mapped_tests" and self.project_artifacts is not None:
                    locked_wheels(self.root, self.project_artifacts, group="execution")
                return {**self._receipts[key], "reused": True}
        result = self._run(command_id, selector=selector, selectors=selectors, test_ids=test_ids)
        if isinstance(result, dict):
            result["elapsed_seconds"] = max(float(result.get("elapsed_seconds") or 0),
                                             time.perf_counter() - started)
            if isinstance(result.get("seconds"), (int, float)):
                subprocess_seconds = result.get("test_process_seconds")
                if not isinstance(subprocess_seconds, (int, float)):
                    subprocess_seconds = result["seconds"]
                result.setdefault("subprocess_seconds", subprocess_seconds)
                setup_seconds = result.get("environment_setup_seconds")
                if not isinstance(setup_seconds, (int, float)):
                    setup_seconds = max(0.0, result["elapsed_seconds"] - subprocess_seconds)
                result.setdefault("setup_seconds", setup_seconds)
            successful = (result.get("passed") is True if command_id == "smoke"
                          else not _verification_receipt_failed(result) and result.get("passed") is not False)
            if key is not None and successful:
                result["validation_input_sha256"] = source
                if command_id == "wheel" and self.wheel_receipt is result:
                    self._wheel_key = key
                elif command_id in {"check", "clippy"} or wheel_hash is not None:
                    self._receipts[key] = dict(result)
        return result

    def _run(self, command_id, selector=None, selectors=None, test_ids=None):
        task = self.root
        if test_ids is not None and command_id != "mapped_tests":
            raise ValueError("test_ids are available only for mapped_tests")
        if command_id == "benchmark":
            if selector is not None or selectors is not None or self.benchmark is None:
                raise ValueError("benchmark requires a configured frozen-workload session and no selector")
            return self.benchmark()
        if command_id == "smoke":
            if selector is not None or selectors is not None or self.smoke is None:
                raise ValueError("smoke requires a configured frozen-workload session and no selector")
            return self.smoke()
        manifest = task / "candidate/native/Cargo.toml"
        toolchain = toolchain_for(ROOT, self.sandbox.scratch)
        cargo, python = toolchain.cargo, toolchain.python
        env = {"RUSTUP_TOOLCHAIN": toolchain.rust_toolchain}
        if platform.system() == "Darwin":
            env["RUSTFLAGS"] = "-C link-arg=-undefined -C link-arg=dynamic_lookup"
        if command_id == "wheel":
            self._wheel_key = None
            self.wheel_receipt = self.final_wheel = self.installed_site = None
            self.candidate_fingerprint = None
            project_data = json.loads((task / "project.json").read_text())
            workspace = prepare_workspace(task, project_data["adapter"], self.sandbox.scratch)
            out = self.sandbox.scratch / "wheelhouse"
            shutil.rmtree(out, ignore_errors=True); out.mkdir(parents=True)
            argv = [toolchain.maturin, "build", "--locked", "--offline", "--release",
                    "--target", toolchain.target,
                    "--manifest-path", str(workspace / "native/Cargo.toml"),
                    "--out", str(out), "--interpreter", toolchain.python]
            if platform.system() == "Linux":
                argv.extend(["--compatibility", "linux"])
            env["CARGO_TARGET_DIR"] = str(self.sandbox.scratch / "wheel-target")
        elif command_id in {"check", "clippy"}:
            if selector is not None or selectors is not None:
                raise ValueError("native build commands do not accept selectors")
            subcommand = {"check": "check", "clippy": "clippy"}[command_id]
            argv = [cargo, subcommand, "--manifest-path", str(manifest), "--locked", "--offline"]
            if command_id == "clippy":
                argv += ["--", "-D", "warnings"]
        elif command_id == "mapped_tests":
            if selector is not None and selectors is not None:
                raise ValueError("mapped_tests accepts selector or selectors, not both")
            chosen = (sorted(self.mapped_tests) if selector is None and selectors is None
                      else [selector] if selector is not None else list(selectors))
            if not chosen or len(chosen) != len(set(chosen)):
                raise ValueError("mapped_tests requires a non-empty set of unique selectors")
            if not chosen or any(item not in self.mapped_tests for item in chosen):
                raise ValueError("selector is not an approved test file")
            if self.final_wheel is None:
                raise RuntimeError("build and install the candidate wheel before running project tests")
            if (self.candidate_fingerprint is not None and
                    _candidate_output_fingerprint(task) != self.candidate_fingerprint):
                return {"argv": ["project-test-runner", *(selectors or ([selector] if selector else ["all"]))], "returncode": 125,
                        "output": "candidate source changed after wheel build; rebuild the wheel before testing",
                        "seconds": 0, "timed_out": False, "runner": "project-test-runner",
                        "tests": []}
            project_data = json.loads((task / "project.json").read_text())
            contract = project_data.get("contract")
            if contract is None:
                adapter = project_data.get("adapter", {})
                candidate = task / "candidate"
                config_file = next((name for name in ("pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg")
                                    if (candidate / name).is_file()), None)
                contract = {"tests": {"runner": "pytest",
                    "files": [self._source_test_path(item) for item in chosen],
                    "roots": adapter.get("test_roots", []), "config": config_file}}
            if test_ids is not None:
                if not self.approved_node_ids or not set(test_ids).issubset(self.approved_node_ids):
                    raise ValueError("test_ids must be controller-collected node IDs from the approved suite")
                if contract.get("tests", {}).get("runner") != "pytest":
                    raise ValueError("exact test IDs are supported only by the pytest runner")
                selected_files = {self._source_test_path(item) for item in chosen}
                if any(self._source_test_path(str(test_id).split("::", 1)[0]
                        .removeprefix("_portlab_upstream_tests/")) not in selected_files
                       for test_id in test_ids):
                    raise ValueError("each test_id must belong to a selected approved test file")
            if selector is not None or selectors is not None:
                contract = json.loads(json.dumps(contract))
                contract["tests"]["files"] = [self._source_test_path(item) for item in chosen]
            if test_ids is not None:
                contract["tests"]["arguments"] = staged_pytest_node_ids(test_ids, contract)
            test_result = run_project_tests(task, contract, self.final_wheel,
                self.project_artifacts or task / "runs/controller/project-artifacts",
                self.sandbox, tree="candidate",
                timeout=project_writer._project_command_timeout("mapped_tests", self.timeout))
            if contract["tests"].get("runner") == "pytest":
                # Permit repair workers to rerun only node IDs observed by the
                # controller in the approved upstream suite.
                self.approved_node_ids.update(failure["node_id"] for failure in
                    test_result.get("failures", []) if isinstance(failure, dict) and
                    isinstance(failure.get("node_id"), str))
            test_count = test_result.get("count", 0)
            timed_out = test_result.get("timed_out", False)
            returncode = test_result.get("returncode", 1)
            return {"argv": ["project-test-runner", *chosen],
                    "returncode": returncode, "output": test_result.get("output", ""),
                    "seconds": test_result.get("seconds", 0), "timed_out": timed_out,
                    "elapsed_seconds": test_result.get("elapsed_seconds"),
                    "environment_setup_seconds": test_result.get("environment_setup_seconds"),
                    "test_process_seconds": test_result.get("test_process_seconds"),
                    "runner": test_result.get("runner", contract["tests"].get("runner")),
                    "tests": test_result.get("tests", contract["tests"].get("files", [])),
                    "installer": test_result.get("installer"),
                    "passed": test_result.get("passed", returncode == 0 and not timed_out),
                    "count": test_count,
                    "executed": test_result.get("executed", test_count),
                    "blocker": test_result.get("blocker"),
                    "failures": test_result.get("failures", []),
                    "progress": test_result.get("progress"),
                    "diagnostic_artifact": test_result.get("diagnostic_artifact"),
                    "diagnostic_sha256": test_result.get("diagnostic_sha256"),
                    "timeout_details": test_result.get("timeout_details"),
                    "memory_limit_bytes": test_result.get("memory_limit_bytes"),
                    "provenance": test_result.get("provenance", {}),
                    "installed_site": test_result.get("installed_site", str(self.installed_site or "")),
                    "python": test_result.get("python", ""),
                    "candidate_wheel_sha256": hashlib.sha256(self.final_wheel.read_bytes()).hexdigest()}
        else:
            raise ValueError("unknown fixed project command")
        if command_id != "mapped_tests":
            sandbox = self.sandbox
            cwd = task
        result = sandbox.run(argv, cwd=cwd,
            timeout=project_writer._project_command_timeout(command_id, self.timeout),
            output_limit=self.output_chars, log=sandbox.scratch / f"{command_id}.log",
            extra_env=env)
        payload = {"argv": result.argv, "returncode": result.returncode,
                   "output": result.output, "seconds": result.seconds,
                   "timed_out": result.timed_out}
        if command_id == "wheel" and result.returncode == 0:
            wheels = list((self.sandbox.scratch / "wheelhouse").glob("*.whl"))
            if len(wheels) != 1:
                raise RuntimeError("Maturin did not produce exactly one candidate wheel")
            site = self.sandbox.scratch / "installed-site"
            adapter_config = json.loads((task / "project.json").read_text())["adapter"]
            project_data = json.loads((task / "project.json").read_text())
            if project_data.get("contract"):
                artifact_dir = self.project_artifacts or task / "runs/controller/project-artifacts"
                public_wheel = build_source_wheel(task, project_data["contract"], artifact_dir,
                    self.sandbox, tree="candidate")
                final_dir = self.sandbox.scratch / "final-wheelhouse"
                shutil.rmtree(final_dir, ignore_errors=True)
                final_dir.mkdir(parents=True)
                final_wheel = merge_native_wheel(public_wheel, wheels[0],
                    adapter_config["extension_import_name"], final_dir)
                dependency_wheels = locked_wheels(task, artifact_dir, group="execution")
                payload["project_wheel"] = str(public_wheel)
                payload["final_wheel"] = str(final_wheel)
            else:
                final_wheel = wheels[0]
            canonicalize_wheel_archive(final_wheel)
            if project_data.get("contract"):
                payload["installation"] = install_public_wheel(final_wheel, site,
                    python=Path(toolchain.python), sandbox=self.sandbox,
                    dependency_wheels=dependency_wheels)
            else:
                payload["installation"] = install_wheel(final_wheel, site, adapter_config)
            if project_data.get("contract"):
                site = Path(payload["installation"]["site"])
            runtime_python = payload["installation"].get("python", toolchain.python)
            import_code = ("import importlib,pathlib; root=pathlib.Path(" + json.dumps(str(site)) + ").resolve(); "
                "public=importlib.import_module(" + json.dumps(adapter_config["module_name"]) + "); "
                "native=importlib.import_module(" + json.dumps(adapter_config["extension_import_name"]) + "); "
                "paths=[pathlib.Path(p).resolve() for x in (public,native) for p in ([x.__file__] if getattr(x,'__file__',None) else list(x.__path__))]; "
                "assert all(x.is_relative_to(root) for x in paths), (paths,root); print(paths)")
            import_check = self.sandbox.run([runtime_python, "-P", "-c", import_code],
                cwd=site, timeout=project_writer._project_command_timeout("wheel", self.timeout), output_limit=2000,
                log=self.sandbox.scratch / "wheel-import.log", extra_env={**project_env(runtime_python), "PYTHONPATH": str(site)})
            payload["installation"]["import_check"] = {"returncode": import_check.returncode,
                "module_file": import_check.output.strip()}
            if import_check.returncode or import_check.timed_out:
                diagnostic_root = task / "runs/controller/project-artifacts"
                diagnostic_root.mkdir(parents=True, exist_ok=True)
                diagnostic_path = diagnostic_root / "wheel-import.log"
                source_log = self.sandbox.scratch / "wheel-import.log"
                if source_log.is_file():
                    shutil.copyfile(source_log, diagnostic_path)
                reference = ("runs/controller/project-artifacts/wheel-import.log"
                             if diagnostic_path.is_file() else None)
                raise RuntimeError(_import_verification_error(import_check, reference))
            self.installed_site = site
            self.final_wheel = final_wheel
            self.candidate_fingerprint = _candidate_output_fingerprint(task)
            payload["final_wheel_sha256"] = hashlib.sha256(final_wheel.read_bytes()).hexdigest()
            if "site_sha256" not in payload["installation"]:
                payload["installation"]["site_sha256"] = installed_site_hash(site)
            self.wheel_receipt = payload
        return payload


def baseline_project(spec, config):
    """Build and test a pinned library wheel without making model calls."""
    if not spec.contract:
        raise RuntimeError("historical project needs configure-project before its baseline can run")
    project_root = Path(spec.root)
    try:
        check_system_requirements(spec.contract)
    except BuildBlocker as error:
        result = {"passed": False, "blocker": error.blocker}
        payload = {"project_id": spec.id, "source_hash": spec.source_hash,
                   "configuration_hash": spec.configuration_hash,
                   "environment_lock_hash": (spec.environment_lock or {}).get("sha256"),
                   "result": result}
        dump(_evidence_root(spec) / "project-baseline.json", payload)
        return payload
    if spec.contract.get("dependencies", {}).get("selection_required"):
        result = {"passed": False, "blocker": {"stage": "discovery",
            "code": "test-profile-ambiguous", "reason": "the project declares multiple test dependency profiles",
            "remedy": "select dependencies.selected_test_profile with configure-project"}}
        payload = {"project_id": spec.id, "source_hash": spec.source_hash,
                   "configuration_hash": spec.configuration_hash,
                   "environment_lock_hash": None, "result": result}
        dump(_evidence_root(spec) / "project-baseline.json", payload)
        return payload
    if spec.environment_lock is None:
        result = {"passed": False, "blocker": {"stage": "environment",
            "code": "dependency-lock-missing", "reason": "project build and test artifacts are not locked; run prepare with --resolve-dependencies",
            "remedy": "run prepare with --resolve-dependencies"}}
        payload = {"project_id": spec.id, "source_hash": spec.source_hash,
                   "configuration_hash": spec.configuration_hash,
                   "environment_lock_hash": None, "result": result}
        dump(_evidence_root(spec) / "project-baseline.json", payload)
        return payload
    scratch = project_root / "runs/sandbox/project-baseline"
    readable = [project_root / "reference", ROOT / ".venv", ROOT / "harness",
                project_root / "runs/controller/project-artifacts"]
    sandbox = sandbox_for(project_root, readable, [], scratch)
    sandbox.preflight()
    try:
        wheel = build_source_wheel(project_root, spec.contract,
            project_root / "runs/controller/project-artifacts", sandbox, tree="reference")
        dependency_wheels = locked_wheels(project_root, project_root / "runs/controller/project-artifacts", group="execution")
        installed = install_public_wheel(wheel, scratch / "reference-installed-site",
            python=Path(toolchain_for(ROOT, scratch).python), sandbox=sandbox,
            dependency_wheels=dependency_wheels)
        result = run_project_tests(project_root, spec.contract, wheel,
            project_root / "runs/controller/project-artifacts", sandbox, tree="reference")
        result["reference_wheel"] = {"path": str(wheel),
            "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
            "installation": installed}
    except Exception as error:
        blocker = getattr(error, "blocker", {"stage": "baseline", "code": "baseline-failed",
                                               "reason": str(error), "remedy": "review project evidence"})
        result = {"passed": False, "blocker": blocker}
    payload = {"project_id": spec.id, "source_hash": spec.source_hash,
               "configuration_hash": spec.configuration_hash,
               "environment_lock_hash": (spec.environment_lock or {}).get("sha256"),
               "result": result}
    dump(_evidence_root(spec) / "project-baseline.json", payload)
    return payload


def _project_run_task(store, run_id, spec):
    record = store.run(run_id)
    metadata = record["metadata"]
    if metadata.get("project_id") != spec.id:
        raise ValueError("run is bound to a different project")
    if (metadata.get("source_hash"), metadata.get("configuration_hash")) != (
            spec.source_hash, spec.configuration_hash):
        raise ValueError("run is bound to stale project source or configuration")
    workers = store.events(run_id, "project_worker")
    if not workers:
        raise ValueError("project run has no completed worker candidate to evaluate")
    task_root = Path(workers[-1]["payload"]["task"]).resolve()
    if not task_root.is_relative_to((Path(spec.root) / ".tasks").resolve()):
        raise ValueError("project run candidate is outside its isolated task directory")
    task_record = json.loads((task_root / "runs/controller/project-task.json").read_text())
    if task_record.get("project_id") != spec.id or task_record.get("configuration_hash") != spec.configuration_hash:
        raise ValueError("project candidate record is stale or belongs to another project")
    return task_root


def _project_checks(spec, task_root, config):
    artifact_root = Path(spec.root) / "runs/controller/project-artifacts"
    scratch = task_root / "runs/sandbox/cli-project-checks"
    readable = [task_root / "candidate", task_root / "reference", task_root / "runs/bundle",
                ROOT / ".toolchain", ROOT / ".venv", ROOT / "harness"]
    if artifact_root.is_dir():
        readable.append(artifact_root)
    sandbox = sandbox_for(task_root, readable, [], scratch)
    sandbox.preflight()
    project_data = json.loads((task_root / "project.json").read_text())
    mapped_tests = project_data.get("contract", {}).get("tests", {}).get("files", [])
    checks = ProjectChecks(task_root, sandbox, mapped_tests,
        config["limits"]["command_timeout"], config["limits"]["output_chars"],
        project_artifacts=artifact_root)
    return checks, sandbox, artifact_root


def verify_project_run(spec, run_id, store, config):
    """Rebuild a project candidate and run its configured suite against its installed wheel."""
    task_root = _project_run_task(store, run_id, spec)
    checks, sandbox, artifact_root = _project_checks(spec, task_root, config)
    report = {"run_id": run_id, "project_id": spec.id, "steps": [], "passed": False}
    try:
        for command in ("check", "clippy"):
            step = checks.run(command)
            report["steps"].append({"name": command, **step})
            if step["returncode"] or step["timed_out"]:
                raise RuntimeError(f"{command} failed")
        wheel = checks.run("wheel")
        report["steps"].append({"name": "wheel", **wheel})
        if wheel["returncode"] or wheel["timed_out"]:
            raise RuntimeError("candidate wheel build or installation failed")
        tests = run_project_tests(task_root, spec.contract, Path(wheel["final_wheel"]),
                                  artifact_root, sandbox, tree="candidate",
                                  timeout=config["limits"]["command_timeout"])
        report["steps"].append({"name": "project_tests", **tests})
        if not tests["passed"]:
            raise RuntimeError("configured project test suite failed against the installed candidate wheel")
        report["passed"] = True
    except Exception as error:
        report["error"] = str(error)
    dump(Path(spec.root) / "runs/bundle" / f"{run_id}-verification.json", report)
    return report


def benchmark_project_run(spec, run_id, store, config):
    """Re-run frozen project workloads with exact-extension provenance checks."""
    task_root = _project_run_task(store, run_id, spec)
    if store.run(run_id)["metadata"].get("workflow") == "cumulative-v1":
        receipt = task_root / "runs/bundle/final-confirmation.json"
        if not receipt.is_file():
            raise ValueError("cumulative run has no completed final measurement")
        performance = json.loads(receipt.read_text())
        return {**performance, "speedup_summary": summarize_performance(performance)}
    evidence = _evidence_root(spec)
    manifest_path = evidence / "frozen-workloads.json"
    baseline_path = evidence / "workload-baseline.json"
    if not manifest_path.is_file() or not baseline_path.is_file():
        raise ValueError("project run has no frozen workload and baseline evidence")
    manifest = json.loads(manifest_path.read_text())
    frozen_hash = workload_hash(manifest)
    lock = json.loads((evidence / "frozen-workloads.lock.json").read_text())
    if lock.get("sha256") != frozen_hash:
        raise ValueError("frozen project workloads changed after baseline")
    manifest, native_call_contract = _load_candidate_native_manifest(
        spec, task_root, manifest, frozen_hash)
    baseline = json.loads(baseline_path.read_text())
    if (baseline.get("source_hash"), baseline.get("configuration_hash"),
            baseline.get("environment_lock_hash"), baseline.get("workload_hash"),
            baseline.get("benchmark_runner_hash"), baseline.get("profile_evidence_version"),
            baseline.get("python")) != (
            spec.source_hash, spec.configuration_hash, (spec.environment_lock or {}).get("sha256"),
            frozen_hash, _benchmark_runner_hash(), PROFILE_EVIDENCE_VERSION, python_identity()):
        raise ValueError("project workload baseline is stale or bound to different inputs")
    baseline_record = json.loads((evidence / "project-baseline.json").read_text())
    reference_wheel = (baseline_record.get("result") or {}).get("reference_wheel") or {}
    wheel_path = Path(reference_wheel["path"]) if reference_wheel.get("path") else None
    reference_site = Path((reference_wheel.get("installation") or {}).get("site", str(Path(spec.root) / "runs/sandbox/project-baseline/reference-installed-site")))
    if (baseline_record.get("source_hash") != spec.source_hash or
            baseline_record.get("configuration_hash") != spec.configuration_hash or
            baseline_record.get("environment_lock_hash") != (spec.environment_lock or {}).get("sha256") or
            not (baseline_record.get("result") or {}).get("passed") or wheel_path is None or
            not wheel_path.is_file() or hashlib.sha256(wheel_path.read_bytes()).hexdigest() != reference_wheel.get("sha256") or
            not reference_site.is_dir() or installed_site_hash(reference_site) !=
            (reference_wheel.get("installation") or {}).get("site_sha256")):
        raise ValueError("installed reference wheel evidence is stale or missing")
    checks, _, _ = _project_checks(spec, task_root, config)

    def benchmark(mode="final"):
        wheel = checks.ensure_wheel()
        if wheel["returncode"] or wheel["timed_out"]:
            return {"passed": False, "error": "candidate wheel build or isolated installation failed"}
        task_spec = replace(spec, root=str(task_root))
        if mode == "smoke":
            candidate = execute_workloads(task_spec, manifest, "candidate", samples=1,
                package_root_override=checks.installed_site, timing_mode="smoke")
            report = _candidate_native_smoke_gate(candidate, baseline, manifest,
                native_call_contract.get("native_entry_points", []),
                (spec.adapter or {}).get("extension_import_name"))
            report.update(measurement_role="native-call smoke gate", timing_mode="smoke",
                          candidate_wheel_sha256=wheel["final_wheel_sha256"],
                          workload_hash=frozen_hash)
            return report
        reference, candidate = execute_paired_workloads(task_spec, manifest, checks.installed_site,
                                                        reference_site=reference_site, mode=mode)
        expected = {row["id"]: row["result"] for row in baseline["results"]}
        actual = {row["id"]: row["result"] for row in candidate["results"]}
        ref_actual = {row["id"]: row["result"] for row in reference["results"]}
        native = {row["id"]: row["native_timed_calls"] for row in candidate["results"]}
        pairs = PROJECT_SEARCH_PROCESS_SAMPLES if mode == "search" else PROJECT_PAIRED_PROCESS_SAMPLES
        timing_batches = PROJECT_SEARCH_TIMING_BATCHES if mode == "search" else PROJECT_FINAL_TIMING_BATCHES
        native_ok = _native_timing_evidence_verified(native, manifest, pairs,
            timing_batches=timing_batches,
            native_entry_points=native_call_contract.get("native_entry_points", []),
            extension_import_name=(spec.adapter or {}).get("extension_import_name"))
        comparison = paired_compare(reference, candidate)
        report = {"passed": expected == actual and ref_actual == actual and native_ok and comparison["passed"],
                "outputs_equivalent": expected == actual and ref_actual == actual,
                "native_calls_verified": native_ok, "native_timed_calls": native,
                "native_call_diagnostics": _native_call_diagnostics(native, manifest,
                    timing_batches=timing_batches,
                    native_entry_points=native_call_contract.get("native_entry_points", []),
                    extension_import_name=(spec.adapter or {}).get("extension_import_name")),
                "native_call_summary": _native_call_summary(native, manifest,
                    timing_batches=timing_batches),
                "comparison": comparison, "workload_hash": frozen_hash,
                "timing_mode": mode,
                "candidate_wheel_sha256": wheel["final_wheel_sha256"],
                "source_hash": spec.source_hash, "configuration_hash": spec.configuration_hash}
        report["speedup_summary"] = summarize_performance(report)
        return report

    checks.benchmark = lambda: benchmark("final")
    checks.smoke = lambda: benchmark("smoke")
    report = checks.run("smoke")
    if report["passed"]:
        report = checks.run("benchmark")
    store.event(run_id, "project_benchmark", report)
    metrics_snapshot(store, run_id, report, "calibration", None, None)
    dump(evidence / f"{run_id}-benchmark.json", report)
    return report


def _evidence_root(spec):
    root = Path(spec.root) / "runs" / "bundle"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _reference_baseline_for_attribution(spec, config):
    """Return a hash-verified installed reference wheel, rebuilding stale evidence."""
    evidence = _evidence_root(spec)
    path = evidence / "project-baseline.json"
    expected_lock = (spec.environment_lock or {}).get("sha256")
    record = json.loads(path.read_text()) if path.is_file() else {}
    wheel = (record.get("result") or {}).get("reference_wheel") or {}
    installation = wheel.get("installation") or {}
    wheel_path = Path(wheel["path"]) if wheel.get("path") else None
    site = Path(installation["site"]) if installation.get("site") else None
    valid = (record.get("source_hash") == spec.source_hash and
        record.get("configuration_hash") == spec.configuration_hash and
        record.get("environment_lock_hash") == expected_lock and
        (record.get("result") or {}).get("passed") is True and
        wheel_path is not None and wheel_path.is_file() and
        hashlib.sha256(wheel_path.read_bytes()).hexdigest() == wheel.get("sha256") and
        site is not None and site.is_dir() and
        installed_site_hash(site) == installation.get("site_sha256"))
    if not valid:
        record = baseline_project(spec, config)
        if not (record.get("result") or {}).get("passed"):
            blocker = (record.get("result") or {}).get("blocker") or {
                "stage": "baseline", "code": "baseline-failed",
                "reason": "installed reference wheel baseline failed",
                "remedy": "resolve the recorded project baseline blocker before profiling workloads"}
            raise BuildBlocker(blocker.get("stage", "baseline"), blocker.get("code", "baseline-failed"),
                               blocker.get("reason", "reference baseline failed"),
                               blocker.get("remedy", "review baseline evidence"))
        wheel = record["result"]["reference_wheel"]
        installation = wheel["installation"]
        site = Path(installation["site"])
    return record, Path(site), wheel


def _manifest_with_native_call_counts(manifest, counts):
    """Create a candidate measurement view without changing pinned workload inputs."""
    from .project_analysis import validate_workloads
    workload_ids = {item["id"] for item in manifest["workloads"]}
    if not isinstance(counts, dict) or set(counts) != workload_ids:
        raise ValueError("candidate native-call contract must cover every frozen workload")
    rows = []
    for original in manifest["workloads"]:
        item = dict(original)
        count = counts[item["id"]]
        if type(count) is not int or count < 0:
            raise ValueError("candidate native-call counts must be non-negative integers")
        if (item.get("case") == "fallback" or not item.get("native_required")) and count:
            raise ValueError("candidate native-call contract enters a pinned fallback workload")
        item["native_calls_per_call"] = count
        item["native_required"] = count > 0
        rows.append(item)
    return validate_workloads({"schema_version": manifest["schema_version"], "workloads": rows})


def _candidate_manifest_for_regions(manifest, opportunities):
    """Bind counter expectations to the currently cumulative set of regions."""
    workload_ids = {item["id"] for item in manifest["workloads"]}
    totals = {workload_id: 0 for workload_id in workload_ids}
    for opportunity in opportunities:
        calls = opportunity.get("candidate_helper_calls_per_public_call")
        if not isinstance(calls, dict) or set(calls) != workload_ids:
            raise ValueError("ranked opportunity has no complete per-workload helper-call map")
        for workload_id, count in calls.items():
            if type(count) is not int or count < 0:
                raise ValueError("ranked opportunity has invalid per-workload helper-call counts")
            totals[workload_id] += count
    return _manifest_with_native_call_counts(manifest, totals)


def _load_candidate_native_manifest(spec, task_root, manifest, frozen_hash):
    """Verify the task's cumulative per-region contract before counter checks."""
    path = Path(task_root) / "runs/bundle/candidate-native-call-contract.json"
    if not path.is_file() or path.is_symlink():
        raise ValueError("candidate native-call contract is missing or unsafe")
    record = json.loads(path.read_text())
    recorded_hash = record.get("sha256")
    unsigned = {key: value for key, value in record.items() if key != "sha256"}
    actual_hash = hashlib.sha256(json.dumps(unsigned, sort_keys=True,
        separators=(",", ":")).encode()).hexdigest()
    if recorded_hash != actual_hash or record.get("workload_hash") != frozen_hash:
        raise ValueError("candidate native-call contract is stale or changed")
    if record.get("schema_version") in {2, 3} and record.get("source") == "writer-boundary":
        counts = record.get("cumulative_calls")
        if not isinstance(counts, dict) or set(counts) != {item["id"] for item in manifest["workloads"]}:
            raise ValueError("candidate native-call contract does not cover the frozen workloads")
        if record.get("schema_version") == 3:
            _validate_writer_native_boundary(manifest, counts,
                record.get("implemented_member_ids"), record.get("native_entry_points"))
        return _manifest_with_native_call_counts(manifest, counts), record
    plan_path = Path(spec.root) / "runs/bundle/research-plan.json"
    if not plan_path.is_file():
        raise ValueError("candidate native-call contract has no reviewed plan")
    plan = json.loads(plan_path.read_text())
    selected_ids = record.get("region_ids")
    if not isinstance(selected_ids, list) or len(selected_ids) != len(set(selected_ids)):
        raise ValueError("candidate native-call contract has invalid region IDs")
    selected = [item for item in plan.get("opportunities", [])
                if project_writer._stable_region_id(item) in set(selected_ids)]
    if sorted(project_writer._stable_region_id(item) for item in selected) != sorted(selected_ids):
        raise ValueError("candidate native-call contract does not match reviewed ranked regions")
    expected = _candidate_manifest_for_regions(manifest, selected)
    expected_counts = {item["id"]: (item["native_calls_per_call"]
        if item["native_required"] else 0) for item in expected["workloads"]}
    expected_regions = [{"region_id": project_writer._stable_region_id(item),
        "file": item.get("file"), "line": item.get("line"),
        "function": item.get("function"),
        "calls": item.get("candidate_helper_calls_per_public_call", {})}
        for item in selected]
    expected_regions.sort(key=lambda item: item["region_id"])
    recorded_regions = record.get("regions")
    if isinstance(recorded_regions, list):
        recorded_regions = sorted(recorded_regions, key=lambda item: item.get("region_id", ""))
    if record.get("cumulative_calls") != expected_counts or recorded_regions != expected_regions:
        raise ValueError("candidate native-call contract differs from reviewed opportunity maps")
    return expected, record


def _native_symbol_verified(symbols, native_entry_points, extension_import_name=None):
    """Match a declared Rust entry against symbols from the configured extension."""
    module_hint = str(extension_import_name or "").strip()
    for observed, count in (symbols or {}).items():
        if int(count or 0) <= 0 or "." not in observed:
            continue
        observed_module, observed_leaf = observed.rsplit(".", 1)
        for value in native_entry_points or []:
            parts = str(value).split(".")
            declared_module = ".".join(parts[:-1])
            expected_module = module_hint or declared_module
            module_matches = (observed_module == expected_module or
                observed_module.endswith("." + expected_module)) if expected_module else (
                    "native" in observed_module.rsplit(".", 1)[-1].lower())
            if parts[-1] == observed_leaf and module_matches:
                return True
    return False


def _native_call_diagnostics(native_timed_calls, manifest, *, timing_batches=9,
                             native_entry_points=None, extension_import_name=None):
    """Explain observed native-counter deltas against the frozen per-call contract."""
    workloads = {item["id"]: item for item in manifest.get("workloads", [])}
    diagnostics = []
    for workload_id, repetitions in native_timed_calls.items():
        contract = workloads.get(workload_id)
        if contract is None or not isinstance(repetitions, list):
            continue
        calls_per_invocation = (contract["native_calls_per_call"]
                                if contract["native_required"] else 0)
        required_total = timing_batches * calls_per_invocation
        for repetition, measurement in enumerate(repetitions, start=1):
            if not isinstance(measurement, dict):
                continue
            observed = measurement.get("delta")
            expected = measurement.get("expected")
            observed_per_invocation = measurement.get("observed_calls_per_invocation")
            timed_invocations = measurement.get("timed_invocations")
            if (observed != required_total or expected != required_total or
                    observed_per_invocation != calls_per_invocation or timed_invocations != timing_batches):
                diagnostics.append({"workload_id": workload_id,
                    "timed_repetition": repetition,
                    "required_calls_per_public_invocation": calls_per_invocation,
                    "observed_calls_across_timing_batches": observed,
                    "observed_calls_per_invocation": observed_per_invocation,
                    "timed_invocations": timed_invocations,
                    "controller_required_total": required_total,
                    "reported_expected_total": expected})
            if (calls_per_invocation and native_entry_points is not None and not _native_symbol_verified(
                        measurement.get("symbols"), native_entry_points, extension_import_name)):
                diagnostics.append({"workload_id": workload_id,
                    "timed_repetition": repetition, "code": "declared-native-symbol-not-observed",
                    "declared_entry_points": list(native_entry_points or []),
                    "observed_symbols": sorted(measurement.get("symbols") or {})})
    return diagnostics


def _native_call_summary(native_timed_calls, manifest, *, timing_batches=9):
    """Expose contract counts in both per-call and timed-batch units."""
    summary = []
    for contract in manifest.get("workloads", []):
        workload_id = contract["id"]
        calls_per_invocation = (contract["native_calls_per_call"]
                                if contract["native_required"] else 0)
        total = timing_batches * calls_per_invocation
        rows = native_timed_calls.get(workload_id, [])
        observed = [row.get("delta") for row in rows if isinstance(row, dict)]
        summary.append({"workload_id": workload_id,
            "required_calls_per_public_invocation": calls_per_invocation,
            "timed_invocations_per_process": timing_batches,
            "expected_calls_across_timing_batches": total,
            "observed_calls_across_timing_batches": observed,
            "all_processes_match": len(observed) == len(rows) and all(value == total for value in observed)})
    return summary


def _native_timing_evidence_verified(native_timed_calls, manifest, process_samples, *,
                                     timing_batches=9, native_entry_points=None,
                                     extension_import_name=None):
    """Validate one native-call observation record per paired process."""
    workloads = {item["id"]: item for item in manifest.get("workloads", [])}
    if native_timed_calls.keys() != workloads.keys():
        return False
    for workload_id, contract in workloads.items():
        repetitions = native_timed_calls[workload_id]
        if not isinstance(repetitions, list) or len(repetitions) != process_samples:
            return False
        calls_per_invocation = (contract["native_calls_per_call"]
                                if contract["native_required"] else 0)
        expected_total = timing_batches * calls_per_invocation
        for record in repetitions:
            if record is None and not contract["native_required"]:
                continue
            if (not isinstance(record, dict) or
                    not record.get("timing_batch_aligned", True) or
                    record.get("delta") != expected_total or
                    record.get("expected") != expected_total or
                    record.get("observed_calls_per_invocation") != calls_per_invocation or
                    record.get("timed_invocations") != timing_batches):
                return False
            if calls_per_invocation and native_entry_points is not None:
                if not isinstance(record.get("symbols"), dict) or not _native_symbol_verified(
                        record.get("symbols"), native_entry_points, extension_import_name):
                    return False
    return True


def _output_mismatch_diagnostics(candidate, baseline):
    """Expose the first differing JSON value per workload without dumping outputs."""
    expected = {row["id"]: row["result"] for row in baseline.get("results", [])}
    actual = {row["id"]: row["result"] for row in candidate.get("results", [])}
    missing = {"missing": True}

    def first_difference(left, right, path):
        if type(left) is type(right) is dict:
            for key in sorted(left.keys() | right.keys()):
                if key not in left or key not in right:
                    return path + [key], left.get(key, missing), right.get(key, missing)
                if left[key] != right[key]:
                    return first_difference(left[key], right[key], path + [key])
        elif type(left) is type(right) is list:
            for index, (a, b) in enumerate(zip(left, right)):
                if a != b:
                    return first_difference(a, b, path + [index])
            return path + ["length"], len(left), len(right)
        return path, left, right

    diagnostics = []
    for workload_id in sorted(expected.keys() | actual.keys()):
        left, right = expected.get(workload_id, missing), actual.get(workload_id, missing)
        if left == right:
            continue
        path, left, right = first_difference(left, right, [])
        diagnostics.append({"workload_id": workload_id, "path": path,
            "expected": json.dumps(left, ensure_ascii=False)[:1000],
            "actual": json.dumps(right, ensure_ascii=False)[:1000]})
        if len(diagnostics) >= 10:
            break
    return diagnostics


def _smoke_phase_evidence(evidence):
    """Unpack initial and two warm probes without treating startup as recurring work."""
    if "smoke_evidence" in evidence:
        evidence = evidence["smoke_evidence"]
        if not isinstance(evidence, dict):
            raise ValueError("reference smoke evidence is missing or invalid")
    rows = evidence.get("results", [])
    if not any("native_accounting_protocol" in row or "smoke_observations" in row for row in rows):
        return [evidence]  # Historical evidence remains readable under its original policy.
    phases = ("initial", "warm-1", "warm-2")
    views = [{**evidence, "results": [], "native_call_phase": phase} for phase in phases]
    for row in rows:
        processes = row.get("smoke_observations")
        calls = row.get("native_timed_calls")
        calls = calls if isinstance(calls, list) else [calls]
        if (row.get("native_accounting_protocol") != "cold-warm-v1" or
                not isinstance(processes, list) or not processes or len(processes) != len(calls) or
                any(not isinstance(probes, list) or len(probes) != len(phases) or
                    [probe.get("phase") if isinstance(probe, dict) else None for probe in probes] != list(phases)
                    for probes in processes)):
            raise ValueError(f"workload {row['id']} has incomplete cold/warm native evidence")
        for index, view in enumerate(views):
            probes = [process[index] for process in processes]
            if any(not isinstance(probe.get("native_timed_calls"), dict) or
                   not isinstance(probe.get("route_observation"), dict) or
                   not isinstance(probe.get("result"), dict) or
                   probe["result"].get("status") not in {"return", "exception"}
                   for probe in probes):
                raise ValueError(f"workload {row['id']} has invalid {phases[index]} evidence")
            if any(probe["result"] != probes[0]["result"] for probe in probes):
                raise ValueError(f"workload {row['id']} has unstable {phases[index]} outputs")
            view["results"].append({**{key: value for key, value in row.items()
                if key not in {"native_accounting_protocol", "smoke_observations"}},
                "result": probes[0]["result"],
                "native_timed_calls": [probe["native_timed_calls"] for probe in probes],
                "route_observations": [probe["route_observation"] for probe in probes]})
        if (calls != [process[-1]["native_timed_calls"] for process in processes] or
                row.get("route_observations") != [process[-1]["route_observation"] for process in processes] or
                row.get("result") != processes[0][0]["result"]):
            raise ValueError(f"workload {row['id']} canonical evidence differs from its cold/warm probes")
    return views


def _candidate_native_smoke_gate(candidate, baseline, manifest, native_entry_points=None,
                                 extension_import_name=None, *, new_entry_points=()):
    phases = _smoke_phase_evidence(candidate)
    references = _smoke_phase_evidence(baseline)
    correctness = _candidate_correctness_smoke_gate(candidate, baseline, manifest)
    # Both warm observations must meet the same recurring-call contract. Cold
    # calls still prove setup/export provenance and pinned fallback behavior.
    gates = [_single_native_smoke_gate(phase, reference, manifest, native_entry_points,
                                     extension_import_name)
             for phase, reference in zip(phases[1:] or phases, references[1:] or references)]
    diagnostics = list(correctness["native_call_diagnostics"]) + [{**item, **({"phase": phase["native_call_phase"]} if "native_call_phase" in phase else {})}
                   for phase, gate in zip(phases[1:] or phases, gates)
                   for item in gate["native_call_diagnostics"]]
    for entry_point in new_entry_points:
        if not any(_native_symbol_verified(record.get("symbols"), [entry_point], extension_import_name)
                   for phase in phases for row in phase["results"]
                   for record in (row["native_timed_calls"] if isinstance(row["native_timed_calls"], list)
                                  else [row["native_timed_calls"]]) if isinstance(record, dict)):
            diagnostics.append({"code": "new-native-symbol-not-observed", "entry_point": entry_point})
    native_ok = bool(gates) and all(gate["native_calls_verified"] for gate in gates) and not diagnostics
    return {**(gates[-1] if gates else correctness),
        "passed": correctness["passed"] and native_ok,
        "outputs_equivalent": correctness["outputs_equivalent"],
        "output_mismatches": correctness["output_mismatches"],
        "native_calls_verified": native_ok, "native_call_diagnostics": diagnostics,
        "initial_native_timed_calls": correctness["initial_native_timed_calls"],
        "smoke_phases": correctness["smoke_phases"],
        "native_accounting_protocol": "cold-warm-v1" if len(phases) == 3 else "legacy"}


def _single_native_smoke_gate(candidate, baseline, manifest, native_entry_points=None,
                                 extension_import_name=None, *, new_entry_points=()):
    """Check installed-wheel output and Rust entry before the paired matrix."""
    expected = {row["id"]: row["result"] for row in baseline.get("results", [])}
    actual = {row["id"]: row["result"] for row in candidate.get("results", [])}
    native = {row["id"]: (row.get("native_timed_calls") if isinstance(
                  row.get("native_timed_calls"), list) else [row.get("native_timed_calls")])
              for row in candidate.get("results", [])}
    native_ok = _native_timing_evidence_verified(native, manifest, 1, timing_batches=1,
        native_entry_points=native_entry_points,
        extension_import_name=extension_import_name)
    diagnostics = _native_call_diagnostics(native, manifest, timing_batches=1,
        native_entry_points=native_entry_points, extension_import_name=extension_import_name)
    for entry_point in new_entry_points:
        if not any(_native_symbol_verified(record.get("symbols"), [entry_point], extension_import_name)
                   for records in native.values() for record in records if isinstance(record, dict)):
            native_ok = False
            diagnostics.append({"code": "new-native-symbol-not-observed", "entry_point": entry_point})
    equivalent = bool(expected) and expected == actual
    return {"passed": equivalent and native_ok, "outputs_equivalent": equivalent,
            "output_mismatches": _output_mismatch_diagnostics(candidate, baseline),
            "native_calls_verified": native_ok, "native_timed_calls": native,
        "native_call_diagnostics": diagnostics,
        "native_call_summary": _native_call_summary(native, manifest, timing_batches=1)}


def _validate_writer_native_boundary(manifest, counts, implemented_member_ids=None,
                                     native_entry_points=None, required_member_ids=None):
    """Accept the writer's per-workload native-call declaration."""
    workload_ids = [item["id"] for item in manifest["workloads"]]
    if not isinstance(counts, dict) or set(counts) != set(workload_ids):
        raise ValueError("writer native boundary must cover every frozen workload ID; "
            "required IDs: " + json.dumps(workload_ids))
    for item in manifest["workloads"]:
        count = counts[item["id"]]
        if type(count) is not int or count < 0:
            raise ValueError(f"workload {item['id']} native-call count must be a non-negative integer")
        if (item.get("case") == "fallback" or not item.get("native_required")) and count:
            raise ValueError(f"workload {item['id']} stays on the Python path and cannot enter native code")
    if not any(counts[item["id"]] > 0 for item in manifest["workloads"] if item.get("role") == "primary"):
        raise ValueError("writer native boundary must enter the extension for at least one primary workload")
    if implemented_member_ids is not None:
        if (not isinstance(implemented_member_ids, list) or
                not implemented_member_ids or
                any(not isinstance(value, str) or not value for value in implemented_member_ids) or
                len(implemented_member_ids) != len(set(implemented_member_ids))):
            raise ValueError("implemented_member_ids must be a unique list of non-empty member IDs")
        if required_member_ids is not None and not set(implemented_member_ids).issubset(set(required_member_ids)):
            raise ValueError("implemented_member_ids must refer to members in the assigned operation task")
    if native_entry_points is not None:
        valid_name = lambda value: (isinstance(value, str) and 0 < len(value) <= 160 and
                                    all(part.isidentifier() for part in value.replace(":", ".").split(".")))
        if (not isinstance(native_entry_points, list) or
                any(not valid_name(value) for value in native_entry_points) or
                len(native_entry_points) != len(set(native_entry_points))):
            raise ValueError("native_entry_points must be a unique list of Rust entry-point names")
        if any(counts[item["id"]] > 0 for item in manifest["workloads"]) and not native_entry_points:
            raise ValueError("native_entry_points are required when a workload enters the extension")
    return {item["id"]: counts[item["id"]] for item in manifest["workloads"]}


def _persist_writer_native_boundary(task_bundle, frozen_hash, counts,
                                    implemented_member_ids=(), native_entry_points=()):
    record = {"schema_version": 3, "source": "writer-boundary", "workload_hash": frozen_hash,
              "cumulative_calls": counts,
              "implemented_member_ids": sorted(set(implemented_member_ids)),
              "native_entry_points": sorted(set(native_entry_points))}
    record["sha256"] = hashlib.sha256(json.dumps(
        {key: value for key, value in record.items() if key != "sha256"},
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    dump(Path(task_bundle) / "candidate-native-call-contract.json", record)
    return record


def _candidate_correctness_smoke_gate(candidate, baseline, manifest):
    phases = _smoke_phase_evidence(candidate)
    references = _smoke_phase_evidence(baseline)
    gates = [_single_correctness_smoke_gate(phase, reference, manifest)
             for phase, reference in zip(phases, references)]
    complete = len(phases) == len(references)
    mismatches = [{**item, **({"phase": phase["native_call_phase"]} if "native_call_phase" in phase else {})}
                  for phase, gate in zip(phases, gates) for item in gate["output_mismatches"]]
    if not complete:
        mismatches.append({"code": "smoke-phase-count-mismatch"})
    return {**gates[-1], "passed": complete and all(gate["passed"] for gate in gates),
        "outputs_equivalent": complete and all(gate["outputs_equivalent"] for gate in gates),
        "output_mismatches": mismatches,
        "fallback_calls_verified": all(gate["fallback_calls_verified"] for gate in gates),
        "native_call_diagnostics": [{**item, **({"phase": phase["native_call_phase"]} if "native_call_phase" in phase else {})}
            for phase, gate in zip(phases, gates) for item in gate["native_call_diagnostics"]],
        "initial_native_timed_calls": gates[0]["native_timed_calls"],
        "smoke_phases": [{"phase": phase.get("native_call_phase", "legacy"),
            "outputs_equivalent": gate["outputs_equivalent"],
            "fallback_calls_verified": gate["fallback_calls_verified"],
            "native_timed_calls": gate["native_timed_calls"],
            "route_observations": {row["id"]: row.get("route_observations", []) for row in phase["results"]}}
            for phase, gate in zip(phases, gates)]}


def _single_correctness_smoke_gate(candidate, baseline, manifest):
    """Check output equivalence and that pinned fallback workloads stay on Python."""
    expected = {row["id"]: row["result"] for row in baseline.get("results", [])}
    actual = {row["id"]: row["result"] for row in candidate.get("results", [])}
    native = {row["id"]: (row.get("native_timed_calls") if isinstance(
                  row.get("native_timed_calls"), list) else [row.get("native_timed_calls")])
              for row in candidate.get("results", [])}
    observations = {identity: [{key: value for key, value in record.items()
                        if key not in {"expected", "candidate_expected", "candidate_calls_per_invocation"}}
                       if isinstance(record, dict) else record for record in records]
              for identity, records in native.items()}
    equivalent = bool(expected) and expected == actual
    fallback_ids = {item["id"] for item in manifest.get("workloads", [])
                    if item.get("case") == "fallback" or not item.get("native_required")}
    fallback_ok = True
    counter_failures = []
    for workload_id, records in native.items():
        for index, record in enumerate(records):
            if not isinstance(record, dict) or record.get("counter_protocol") != "entry-counter-v1":
                continue
            counter, observed = record.get("counter_delta"), record.get("delta")
            if record.get("extension_loaded") and (type(counter) is not int or counter != observed):
                counter_failures.append({"code": "native-counter-entry-mismatch", "workload_id": workload_id,
                    "process_index": index, "profiled_entries": observed, "counter_delta": counter,
                    "remedy": "fast_call_count must count each native entry once; sum disjoint counters, "
                              "not packet totals that already include earlier boundaries"})
    for workload_id in fallback_ids:
        for measurement in native.get(workload_id) or []:
            observed = measurement.get("delta") if isinstance(measurement, dict) else measurement
            if observed:
                fallback_ok = False
    return {"passed": equivalent and fallback_ok and not counter_failures, "outputs_equivalent": equivalent,
            "output_mismatches": _output_mismatch_diagnostics(candidate, baseline),
            "fallback_calls_verified": fallback_ok,
            "native_boundary_verification": "deferred until the writer submits per-workload counts",
            "native_timed_calls": observations,
            "measurement_role": "correctness smoke gate",
            "native_call_diagnostics": counter_failures + _native_call_diagnostics(
                {key: value for key, value in native.items() if key in fallback_ids},
                {"workloads": [{**item, "native_calls_per_call": 0, "native_required": False}
                               for item in manifest.get("workloads", []) if item["id"] in fallback_ids]},
                timing_batches=1)}


def _verification_receipt_failed(receipt):
    """Treat incomplete verifier receipts as failures instead of crashing acceptance."""
    return (not isinstance(receipt, dict) or
            isinstance(receipt.get("returncode"), bool) or
            not isinstance(receipt.get("returncode"), int) or
            not isinstance(receipt.get("timed_out"), bool) or
            receipt["returncode"] != 0 or receipt["timed_out"] or
            bool(receipt.get("error")))
