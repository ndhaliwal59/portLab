"""Fixed offline checks and acceptance gate for the SQLParse pilot."""
from __future__ import annotations
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import re
import time
import subprocess
import tarfile

from .runtime import ROOT, dump
from .git import Git


class SqlparseChecks:
    supports_benchmark = True

    def __init__(self, root, sandbox, mapped, timeout=300, output_chars=24000):
        self.root, self.sandbox = Path(root), sandbox
        self.mapped = set(mapped)
        self.timeout, self.output_chars = timeout, output_chars
        toolchain = ROOT / ".toolchain/rustup/toolchains/1.99.1-x86_64-apple-darwin/bin"
        bin_dir = sandbox.scratch / "sqlparse-bin"
        bin_dir.mkdir(exist_ok=True)
        for name in ("cargo", "cargo-clippy", "clippy-driver", "rustc"):
            link = bin_dir / name
            if not link.exists():
                link.symlink_to(toolchain / name)
        self.env = {"PATH": f"{bin_dir}:{sandbox.env['PATH']}", "RUSTC": str(toolchain / "rustc")}

    def run(self, command_id, selector=None):
        if command_id == "benchmark":
            return self._benchmark(selector)
        cargo = str(self.sandbox.scratch / "sqlparse-bin/cargo")
        python = str(ROOT / ".venv/bin/python")
        manifest = "pilots/sqlparse/native/Cargo.toml"
        env = {**self.env, "PYTHONPATH": str(self.root / "pilots/sqlparse/candidate")}
        if command_id in {"check", "clippy"}:
            if selector is not None:
                raise ValueError("this command has no selector")
            argv = [cargo, "check" if command_id == "check" else "clippy", "--manifest-path", manifest,
                    "--locked", "--offline", "--message-format=json"]
            if command_id == "clippy":
                argv += ["--", "-D", "warnings"]
        elif command_id == "build":
            if selector is not None:
                raise ValueError("this command has no selector")
            argv = [str(ROOT / ".venv/bin/maturin"), "build", "--manifest-path", manifest,
                    "--offline", "--interpreter", python, "--out", str(self.sandbox.scratch / "wheels")]
        elif command_id == "mapped_tests":
            selected = sorted(self.mapped) if selector is None else [selector]
            if not selected or any(path not in self.mapped for path in selected):
                raise ValueError("selector is not a mapped SQLParse test")
            argv = [python, "-m", "pytest", "--import-mode=importlib", "-c",
                    "pilots/sqlparse/reference/pyproject.toml", "-q", *selected]
            env["PYTHONPATH"] = f"{self.root / 'pilots/sqlparse/candidate'}:{self.root / 'pilots/sqlparse/reference'}"
            argv += ["-o", f"cache_dir={self.sandbox.scratch / 'pytest_cache'}"]
        else:
            raise ValueError("unknown command ID")
        result = self.sandbox.run(argv, cwd=self.root, timeout=self.timeout,
                                  output_limit=self.output_chars,
                                  log=self.root / "runs/controller" / f"sqlparse-{command_id}.log",
                                  extra_env=env)
        payload = asdict(result)
        if command_id == "build" and result.returncode == 0:
            self._install_extension()
        return payload

    def _benchmark(self, selector=None):
        if selector is not None:
            raise ValueError("benchmark has no selector")
        started = time.monotonic()
        python = str(ROOT / ".venv/bin/python")
        build_argv = [str(ROOT / ".venv/bin/maturin"), "build",
                      "--manifest-path", "pilots/sqlparse/native/Cargo.toml",
                      "--release", "--offline", "--interpreter", python,
                      "--out", str(self.sandbox.scratch / "wheels")]
        build = self.sandbox.run(build_argv, cwd=self.root, timeout=self.timeout,
            output_limit=self.output_chars,
            log=self.root / "runs/controller/sqlparse-benchmark-release-build.log",
            extra_env=self.env)
        if build.returncode:
            return {**asdict(build), "phase": "release_build"}
        self._install_extension()

        scenarios = [
            ("micro_reference", "pilots/sqlparse/bench.py", "reference", "reference"),
            ("micro_candidate", "pilots/sqlparse/bench.py", "candidate", "candidate"),
            ("large_reference", "pilots/sqlparse/bench_large.py", "reference", "reference"),
            ("large_candidate", "pilots/sqlparse/bench_large.py", "candidate", "candidate"),
        ]
        raw = {}
        for name, script, mode, package in scenarios:
            env = {**self.env, "PYTHONPATH": str(self.root / f"pilots/sqlparse/{package}")}
            result = self.sandbox.run([python, script, mode], cwd=self.root,
                timeout=self.timeout, output_limit=self.output_chars,
                log=self.root / "runs/controller" / f"sqlparse-{name}.log", extra_env=env)
            if result.returncode:
                return {**asdict(result), "phase": name, "release_build_output": build.output}
            try:
                raw[name] = json.loads(result.output)
            except json.JSONDecodeError as error:
                return {**asdict(result), "phase": name,
                        "error": f"invalid benchmark JSON: {error}"}

        workloads = {}
        for reference_key, candidate_key, median_key in (
            ("micro_reference", "micro_candidate", "median_seconds_per_call"),
            ("large_reference", "large_candidate", "median_seconds"),
        ):
            reference = raw[reference_key]["results"]
            candidate = raw[candidate_key]["results"]
            for workload in sorted(set(reference) & set(candidate)):
                ref, cand = reference[workload], candidate[workload]
                workloads[workload] = {
                    "reference_median_seconds": ref[median_key],
                    "candidate_median_seconds": cand[median_key],
                    "speedup": ref[median_key] / cand[median_key],
                    "reference_samples_seconds": ref.get("samples_seconds_per_call", ref.get("samples_seconds")),
                    "candidate_samples_seconds": cand.get("samples_seconds_per_call", cand.get("samples_seconds")),
                    "input_bytes": ref["input_bytes"],
                }
        artifact = self.root / "runs/bundle/sqlparse-benchmark.json"
        report = {"mode": "release", "version": raw["micro_candidate"].get("version"),
                  "workloads": workloads, "raw_samples": raw,
                  "release_build_output": build.output}
        dump(artifact, report)
        summary = {name: {"speedup": round(value["speedup"], 3),
                          "reference_median_seconds": value["reference_median_seconds"],
                          "candidate_median_seconds": value["candidate_median_seconds"]}
                   for name, value in workloads.items()}
        return {"argv": ["fixed SQLParse release benchmark template"], "returncode": 0,
                "output": json.dumps(summary, sort_keys=True),
                "seconds": time.monotonic() - started, "timed_out": False,
                "artifact": str(artifact.relative_to(self.root))}

    def _install_extension(self):
        import zipfile
        wheels = sorted((self.sandbox.scratch / "wheels").glob("*.whl"))
        if not wheels:
            raise RuntimeError("SQLParse build produced no wheel")
        with zipfile.ZipFile(wheels[-1]) as wheel:
            names = [name for name in wheel.namelist()
                     if name.startswith("_sqlparse_rs/") and name.endswith(".so")]
            if len(names) != 1:
                raise RuntimeError("wheel must contain exactly one SQLParse extension")
            destination = self.root / "pilots/sqlparse/candidate" / names[0]
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(wheel.read(names[0]))


class SqlparseVerifier:
    def __init__(self, task, checks):
        self.task, self.checks = task, checks

    def run(self):
        task, root = self.task, self.task.root
        report = {"module": task.module, "steps": [], "passed": False}
        try:
            archive = root / "pilots/sqlparse/vendor/sqlparse-0.6.0.tar.gz"
            if hashlib.sha256(archive.read_bytes()).hexdigest() != "113c35c75365ab9cc9c7231d68c6428fb11c085fc8e9eb1ad659b7ddbf6cd2b9":
                raise ValueError("pinned SQLParse source archive hash changed")
            with tarfile.open(archive, "r:gz") as bundle:
                source = bundle.extractfile("sqlparse-0.6.0/sqlparse/keywords.py").read()
            if source != (root / "pilots/sqlparse/reference/sqlparse/keywords.py").read_bytes():
                raise ValueError("SQLParse reference source differs from the pinned archive")
            unexpected = set(Git(root).changed(task.base)) - set(task.outputs)
            if unexpected:
                raise ValueError(f"unexpected changed files: {sorted(unexpected)}")
            rust = (root / task.rust_file).read_text()
            # Unit-test assertions and unwraps are confined to cfg(test); keep
            # the production-safety policy focused on code shipped in the wheel.
            production_rust = rust.split("#[cfg(test)]", 1)[0]
            if re.search(r"\bunsafe\s*(?:\{|impl|fn|extern|trait)|\.\s*(?:unwrap|expect)\s*\(|\b(?:panic|todo|unimplemented|assert|assert_eq|assert_ne|unreachable)\s*!", production_rust):
                raise ValueError("Rust output contains prohibited constructs")
            for command in ("check", "clippy", "build", "mapped_tests", "benchmark"):
                step = self.checks.run(command)
                report["steps"].append({"name": command, **step})
                if step["returncode"]:
                    raise ValueError(f"{command} failed")
                if command == "benchmark":
                    artifact = root / "runs/bundle/sqlparse-benchmark.json"
                    if not artifact.is_file() or not json.loads(artifact.read_text()).get("raw_samples"):
                        raise ValueError("benchmark did not retain raw samples")
            python = str(ROOT / ".venv/bin/python")
            env = {"PYTHONPATH": str(root / "pilots/sqlparse/candidate")}
            commands = [
                ("provenance", [python, "-c", "import sqlparse.keywords as k; assert k._sqlparse_rs is not None; raw=k._sqlparse_rs.find_delimited_spans('select $$x$$'); assert raw is not None; expected=k.DelimitedSpans(*raw); actual=k.find_delimited_spans('select $$x$$'); assert actual.openers == expected.openers and actual._closers == expected._closers; print(k.__file__)"]),
                ("full_upstream_suite", [python, "-m", "pytest", "--import-mode=importlib", "-c", str(root / "pilots/sqlparse/reference/pyproject.toml"), "-o", f"cache_dir={self.checks.sandbox.scratch / 'pytest_cache'}", "-q", str(root / "pilots/sqlparse/reference/tests")]),
            ]
            for name, argv in commands:
                result = self.checks.sandbox.run(argv, cwd=root, timeout=self.checks.timeout,
                    output_limit=self.checks.output_chars,
                    log=root / "runs/controller" / f"sqlparse-{name}.log", extra_env=env)
                step = asdict(result)
                report["steps"].append({"name": name, **step})
                if result.returncode:
                    raise ValueError(f"{name} failed")
            report["passed"] = True
        except Exception as error:
            report["error"] = str(error)
        from .runtime import dump
        dump(root / "runs/bundle/verification.json", report)
        return report
