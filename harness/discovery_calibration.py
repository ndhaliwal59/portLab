"""Offline, image-bound PyO3 boundary calibration used by discovery-v3."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import sysconfig
import time

from .runtime import ROOT, dump
from .source_identity import python_identity


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def calibrate(evidence_root):
    """Build the fixed PyO3 fixture offline and persist median boundary costs."""
    evidence_root = Path(evidence_root)
    fixture = ROOT / "harness/templates/discovery-calibration"
    lock = ROOT / ".toolchain/portlab-ready.json"
    if not lock.is_file():
        return {"complete": False, "reason": "toolchain-image-fingerprint-missing"}
    stamp = json.loads(lock.read_text())
    source_fingerprint = hashlib.sha256((fixture / "Cargo.toml").read_bytes() +
        (fixture / "Cargo.lock").read_bytes() + (fixture / "src/lib.rs").read_bytes()).hexdigest()
    key = hashlib.sha256(json.dumps({"source": source_fingerprint,
        "toolchain": stamp, "python": python_identity()}, sort_keys=True,
        separators=(",", ":")).encode()).hexdigest()
    path = Path(evidence_root) / "discovery-calibration.json"
    cached = json.loads(path.read_text()) if path.is_file() else {}
    if cached.get("fingerprint") == key and cached.get("complete") is True:
        return cached
    target = Path(evidence_root) / "discovery-calibration-target"
    cargo = ROOT / ".toolchain/cargo/bin/cargo"
    rustup_home = ROOT / ".toolchain" / f"rustup-{sys.platform}-{os.uname().machine}"
    python = ROOT / ".venv/bin/python"
    env = {"PATH": f"{python.parent}:{ROOT}/.toolchain/cargo/bin:/usr/bin:/bin",
           "HOME": str(ROOT / ".toolchain/home"), "CARGO_HOME": str(ROOT / ".toolchain/cargo"),
           "RUSTUP_HOME": str(rustup_home), "RUSTUP_AUTO_INSTALL": "0",
           "CARGO_NET_OFFLINE": "true",
           "PYO3_PYTHON": str(python),
           "PYO3_BUILD_EXTENSION_MODULE": "1",
           "PYO3_USE_ABI3_FORWARD_COMPATIBILITY": "1"}
    if sys.platform == "darwin":
        env["RUSTFLAGS"] = "-C link-arg=-undefined -C link-arg=dynamic_lookup"
    try:
        subprocess.run([str(cargo), "build", "--offline", "--locked", "--release",
                        "--manifest-path", str(fixture / "Cargo.toml"), "--target-dir", str(target)],
                       cwd=fixture, env=env, check=True, capture_output=True, text=True, timeout=600)
        library_name = "lib_portlab_native.dylib" if sys.platform == "darwin" else "lib_portlab_native.so"
        library = target / "release" / library_name
        extension = Path(evidence_root) / ("_portlab_native" + sysconfig.get_config_var("EXT_SUFFIX"))
        shutil.copyfile(library, extension)
        spec = importlib.util.spec_from_file_location("_portlab_native", extension)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        values = list(range(128))
        baseline = object()
        samples = {"ffi": [], "list_int_128": [], "int": [], "str": []}
        for _ in range(2):
            for _ in range(10_000):
                module.noop(baseline)
                module.sum_ints(values)
                module.echo_int(19)
                module.echo_string("portlab")
        for _ in range(5):
            n = 100_000
            started = time.perf_counter_ns()
            for _ in range(n):
                module.noop(baseline)
            samples["ffi"].append((time.perf_counter_ns() - started) / n / 1e9)
            started = time.perf_counter_ns()
            for _ in range(n):
                module.sum_ints(values)
            samples["list_int_128"].append((time.perf_counter_ns() - started) / n / 1e9)
            started = time.perf_counter_ns()
            for _ in range(n):
                module.echo_int(19)
            int_total = (time.perf_counter_ns() - started) / n / 1e9
            samples["int"].append(max(0, int_total - statistics.median(samples["ffi"])))
            started = time.perf_counter_ns()
            for _ in range(n):
                module.echo_string("portlab")
            str_total = (time.perf_counter_ns() - started) / n / 1e9
            samples["str"].append(max(0, str_total - statistics.median(samples["ffi"])))
        ffi = statistics.median(samples["ffi"])
        list_conversion = max(0.0, statistics.median(samples["list_int_128"]) - ffi)
        result = {"schema": "discovery-calibration-v1", "complete": True,
            "fingerprint": key, "source_fingerprint": source_fingerprint,
            "image_fingerprint": hashlib.sha256(json.dumps(stamp, sort_keys=True,
                separators=(",", ":")).encode()).hexdigest(),
            "python": python_identity(), "toolchain": {"cargo": stamp.get("rust"),
                "lock_sha256": _sha(fixture / "Cargo.lock")},
            "costs": {"ffi_seconds": ffi, "conversion_seconds": {
                "default": 0.0, "builtins.int": statistics.median(samples["int"]),
                "builtins.str": statistics.median(samples["str"]),
                "builtins.list_int_128": list_conversion}},
            "raw_medians_seconds": {key: statistics.median(values)
                for key, values in samples.items()} }
        dump(path, result)
        return result
    except (OSError, subprocess.SubprocessError, ImportError, AttributeError, ValueError) as error:
        detail = str(error).strip().replace("\n", " ")[:500]
        return {"schema": "discovery-calibration-v1", "complete": False,
                "fingerprint": key, "reason": type(error).__name__ +
                    (": " + detail if detail else "")}
    finally:
        try:
            extension.unlink(missing_ok=True)
        except UnboundLocalError:
            pass
