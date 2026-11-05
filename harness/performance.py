"""Release-mode, isolated upstream/native measurements and conservative gates."""
from __future__ import annotations
import hashlib
import json
import math
import platform
import random
import statistics
import time
from pathlib import Path

from .git import Git
from .performance_worker import suite, suite_hash
from .runtime import ROOT, assert_upstream, dump
from .verify import Verifier


DEFAULTS = {"samples": 9, "sample_seconds": .015, "max_rounds": 3,
            "min_speedup": 1.03, "max_case_slowdown": 1.10}


def benchmark_hash():
    return hashlib.sha256(Path(__file__).read_bytes() + Path(__file__).with_name("performance_worker.py").read_bytes()).hexdigest()


def source_fingerprint(task):
    paths = sorted(set(task.outputs + [task.registration, "rust/ported.json", "rust/Cargo.toml", "rust/Cargo.lock"]))
    return hashlib.sha256(json.dumps({p: hashlib.sha256((task.root / p).read_bytes()).hexdigest()
                                   for p in paths if (task.root / p).is_file()}, sort_keys=True).encode()).hexdigest()


def interval(values):
    ordered = sorted(values)
    return [ordered[int(.025 * (len(ordered) - 1))], ordered[int(.975 * (len(ordered) - 1))]]


def ratios(before, after, seed=731):
    rng = random.Random(seed)
    samples = [statistics.median(rng.choices(before, k=len(before))) /
               statistics.median(rng.choices(after, k=len(after))) for _ in range(1500)]
    return statistics.median(before) / statistics.median(after), interval(samples)


def compare(baseline, candidate, policy):
    """No absolute wall-clock assertions in unit tests; compare measured cases."""
    if not all(r.get("passed") and r.get("behavior", {}).get("passed") and r.get("build_mode") == "release"
               for r in (baseline, candidate)):
        raise ValueError("performance comparison requires behavior-verified release evidence")
    for field in ("suite_hash", "benchmark_hash", "machine", "settings", "build_mode"):
        if baseline[field] != candidate[field]:
            raise ValueError(f"performance evidence differs in {field}")
    before = {c["name"]: c for c in baseline["cases"]}
    after = {c["name"]: c for c in candidate["cases"]}
    if not before or before.keys() != after.keys():
        raise ValueError("performance case set changed")
    cases = []
    rng = random.Random(481)
    aggregate = [[] for _ in range(1500)]
    normalized_aggregate = [[] for _ in range(1500)]
    regressions = []
    for name in sorted(before):
        a, b = before[name]["native_samples_ns"], after[name]["native_samples_ns"]
        upstream_a, upstream_b = before[name]["upstream_samples_ns"], after[name]["upstream_samples_ns"]
        if any(len(values) != baseline["settings"]["samples"] or
               any(not math.isfinite(x) or x <= 0 for x in values) for values in (a, b, upstream_a, upstream_b)):
            raise ValueError("invalid performance samples")
        normalized_a = [n / u for n, u in zip(a, upstream_a)]
        normalized_b = [n / u for n, u in zip(b, upstream_b)]
        speedup, ci = ratios(a, b)
        normalized, normalized_ci = ratios(normalized_a, normalized_b)
        cases.append({"name": name, "speedup": speedup, "ci95": ci,
                      "normalized_speedup": normalized, "normalized_ci95": normalized_ci})
        if speedup < 1 / policy["max_case_slowdown"] and ci[1] < 1:
            regressions.append(name)
        for draw in aggregate:
            draw.append(math.log(statistics.median(rng.choices(a, k=len(a))) /
                                 statistics.median(rng.choices(b, k=len(b)))))
        for draw in normalized_aggregate:
            draw.append(math.log(statistics.median(rng.choices(normalized_a, k=len(a))) /
                                 statistics.median(rng.choices(normalized_b, k=len(b)))))
    geometric = math.exp(statistics.mean(math.log(c["speedup"]) for c in cases))
    ci = interval([math.exp(statistics.mean(draw)) for draw in aggregate])
    normalized = math.exp(statistics.mean(math.log(c["normalized_speedup"]) for c in cases))
    normalized_ci = interval([math.exp(statistics.mean(draw)) for draw in normalized_aggregate])
    return {"passed": not regressions and geometric >= policy["min_speedup"] and ci[0] > 1 and
            normalized >= policy["min_speedup"] and normalized_ci[0] > 1,
            "geomean_speedup": geometric, "ci95": ci, "regressions": regressions, "cases": cases,
            "normalized_geomean_speedup": normalized, "normalized_ci95": normalized_ci,
            "policy": {"min_speedup": policy["min_speedup"], "max_case_slowdown": policy["max_case_slowdown"]}}


class Benchmarker:
    def __init__(self, task, checks, config):
        self.task, self.checks = task, checks
        self.settings = {**DEFAULTS, **config.get("performance", {})}

    def worker(self, target, mode, loops=None, seed=0):
        task = self.task
        argv = [str(ROOT / ".venv/bin/python"), "-P", "-m", "harness.performance_worker",
                "--package-root", str(task.root / ("upstream" if target == "upstream" else "work")),
                "--module", task.module, "--symbol", task.symbol, "--target", target, "--mode", mode,
                "--loops", json.dumps(loops or {}), "--sample-seconds", str(self.settings["sample_seconds"]),
                "--seed", str(seed)]
        result = self.checks.sandbox.run(argv, timeout=self.checks.timeout, output_limit=250000,
                                         extra_env={"PYTHONPATH": str(ROOT)})
        if result.returncode or result.timed_out:
            raise RuntimeError(f"benchmark worker failed: {result.output[-3000:]}")
        return json.loads(result.output)

    def run(self):
        task = self.task
        workloads = suite(task.module)  # Unsupported suites fail before building.
        if set(task.functions) != {c["function"] for c in workloads}:
            raise ValueError("performance workloads must cover every declared function")
        start = time.time()
        fingerprint = source_fingerprint(task)
        self.checks.release = True
        verification = Verifier(task, self.checks).run()
        if not verification["passed"]:
            return {"passed": False, "behavior": verification.get("error"), "fingerprint": fingerprint}
        original = self.worker("upstream", "semantics")["outcomes"]
        native = self.worker("native", "semantics")["outcomes"]
        mismatches = {name: {"upstream": expected, "native": native.get(name)} for name, expected in original.items()
                      if native.get(name) != expected}
        if mismatches:
            return {"passed": False, "behavior": {"protocol_mismatches": mismatches}, "fingerprint": fingerprint}
        timings = {side: {c["name"]: [] for c in workloads} for side in ("upstream", "native")}
        calibration = {side: self.worker(side, "calibrate") for side in timings}
        loops = {side: {name: d["loops"] for name, d in calibration[side]["data"].items()} for side in timings}
        for c in workloads:
            name = c["name"]
            if calibration["upstream"]["data"][name]["outcome"] != calibration["native"]["data"][name]["outcome"]:
                raise ValueError(f"benchmark behavior differs: {name}")
        for sample in range(self.settings["samples"]):
            # Alternating interpreter order reduces consistent first/second bias.
            for side in (("upstream", "native") if sample % 2 == 0 else ("native", "upstream")):
                response = self.worker(side, "sample", loops[side], seed=sample)
                for c in workloads:
                    name = c["name"]
                    if response["data"][name]["outcome"] != calibration[side]["data"][name]["outcome"]:
                        raise ValueError(f"unstable benchmark behavior: {name}")
                    timings[side][name].append(response["data"][name]["ns"])
        cases = []
        for c in workloads:
            name = c["name"]
            upstream, native = timings["upstream"][name], timings["native"][name]
            speedup, ci = ratios(upstream, native)
            cases.append({"name": name, "function": c["function"], "upstream_samples_ns": upstream,
                          "native_samples_ns": native, "upstream_ns": statistics.median(upstream),
                          "native_ns": statistics.median(native), "speedup": speedup, "ci95": ci,
                          "outcome": calibration["native"]["data"][name]["outcome"]})
        profile = self.worker("native", "profile", loops["native"])["profile"]
        assert_upstream(task.root)
        if source_fingerprint(task) != fingerprint:
            raise RuntimeError("source changed during performance measurement")
        report = {"passed": True, "module": task.module, "run_id": task.id, "fingerprint": fingerprint,
                  "suite_hash": suite_hash(task.module), "build_mode": "release", "at": start,
                  "benchmark_hash": benchmark_hash(),
                  "seconds": time.time() - start, "machine": {"platform": platform.platform(),
                  "machine": platform.machine(), "python": calibration["native"]["python"]},
                  "settings": {"samples": self.settings["samples"], "sample_seconds": self.settings["sample_seconds"]},
                  "method": "Separate interpreters; warmup; calibrated loops; alternating side/order; GC disabled in timing; medians and bootstrap 95% intervals. Python call overhead included, import/build/profile excluded. Equal case weights, not an application throughput estimate.",
                  "behavior": {"passed": True, "protocol_probes": len(original), "steps": [{"name": s["name"], "returncode": s["returncode"]}
                                                           for s in verification["steps"]]},
                  "cases": cases,
                  "geomean_speedup": math.exp(statistics.mean(math.log(c["speedup"]) for c in cases)),
                  "bottlenecks": [{"name": c["name"], "slowdown_vs_upstream": 1/c["speedup"], "native_ns": c["native_ns"]}
                                  for c in sorted(cases, key=lambda c: c["speedup"])[:10]],
                  "profile": profile}
        folder = task.root / "runs/bundle/performance"
        dump(folder / f"{time.time_ns()}.json", report)
        dump(folder / "latest.json", report)
        return report
