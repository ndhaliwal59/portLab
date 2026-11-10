"""Run a frozen JSON workload in one reference or candidate interpreter."""
from __future__ import annotations

import argparse
import ast
import base64
import cProfile
import importlib
import importlib.machinery
import json
import math
import os
from pathlib import Path
import pstats
import resource
import platform
import sys
import time
import timeit
import types


def snapshot(value, active=None):
    active = set() if active is None else active
    if value is None or type(value) in (str, bool, int):
        return {"type": f"{type(value).__module__}.{type(value).__qualname__}", "value": value}
    if type(value) is float:
        return {"type": "builtins.float", "value": repr(value) if math.isfinite(value) else str(value)}
    if type(value) is bytes:
        return {"type": "builtins.bytes", "value": base64.b64encode(value).decode("ascii")}
    if type(value) is bytearray:
        return {"type": "builtins.bytearray", "value": base64.b64encode(value).decode("ascii")}
    identity = id(value)
    if identity in active:
        raise TypeError("workload result contains a reference cycle")
    active.add(identity)
    try:
        if isinstance(value, (list, tuple)):
            payload = [snapshot(item, active) for item in value]
        elif isinstance(value, dict):
            payload = [[snapshot(key, active), snapshot(item, active)] for key, item in value.items()]
        elif hasattr(value, "__dict__"):
            payload = {key: snapshot(item, active) for key, item in sorted(vars(value).items())
                       if not key.startswith("_")}
        else:
            raise TypeError(f"unsupported result type: {type(value).__module__}.{type(value).__qualname__}")
        return {"type": f"{type(value).__module__}.{type(value).__qualname__}", "value": payload}
    finally:
        active.remove(identity)


def native_extension_names(_observation):
    """Return only the configured PortLab extension when it is a binary module."""
    configured = os.environ.get("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME")
    if not configured:
        return set()
    configured_module = sys.modules.get(configured)
    if isinstance(configured_module, types.ModuleType):
        filename = getattr(configured_module, "__file__", None)
        if filename and any(filename.endswith(suffix) for suffix in importlib.machinery.EXTENSION_SUFFIXES):
            return {configured}
    return set()


def native_call_count():
    """Read a counter only from PortLab's configured, loaded binary extension."""
    configured = os.environ.get("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME")
    native = sys.modules.get(configured) if configured else None
    filename = getattr(native, "__file__", None)
    if not isinstance(native, types.ModuleType) or not filename or not any(
            filename.endswith(suffix) for suffix in importlib.machinery.EXTENSION_SUFFIXES):
        return None
    counter = getattr(native, "fast_call_count", None)
    return counter() if callable(counter) else None


def decode(value):
    if isinstance(value, list):
        return [decode(x) for x in value]
    if isinstance(value, dict):
        if set(value) == {"$portlab", "base64"} and value["$portlab"] == "bytes":
            return base64.b64decode(value["base64"], validate=True)
        if set(value) == {"$portlab", "bytearray"} and value["$portlab"] == "bytearray":
            return bytearray(base64.b64decode(value["base64"], validate=True))
        if set(value) == {"$portlab", "items"} and value["$portlab"] == "tuple":
            return tuple(decode(x) for x in value["items"])
        return {key: decode(item) for key, item in value.items()}
    return value


def project(value, operations):
    for operation in operations:
        if "attribute" in operation:
            value = getattr(value, operation["attribute"])
        else:
            value = value[operation["index"]]
    return value


def outcome(function, args, kwargs, projection):
    try:
        return {"status": "return", "value": snapshot(project(function(*args, **kwargs), projection))}
    except Exception as error:
        # Compare structured location/code attributes as well as display text.
        # Many parsers and validators expose offsets that can silently change
        # while producing the same exception message.
        known = ("pos", "lineno", "colno", "offset", "errno", "code", "filename")
        details = getattr(error, "__dict__", {})
        attributes = {key: details[key] for key in known
                      if isinstance(details, dict) and key in details and
                      type(details[key]) in (str, int, bool, float, type(None))}
        return {"status": "exception", "class": f"{type(error).__module__}.{type(error).__qualname__}",
                "message": str(error), "args": snapshot(error.args), "attributes": attributes}


def timed_call(function, args, kwargs):
    try:
        function(*args, **kwargs)
    except Exception:
        # Invalid and fallback workloads remain timed without aborting the process.
        pass


def profile_call(function, args, kwargs, source_root):
    """Attribute one public call to Python source files in the installed project.

    This is diagnostic evidence only; the independent unprofiled samples remain
    the denominator used for workload-level estimates and acceptance.
    """
    root = Path(source_root).resolve()
    profiler = cProfile.Profile()
    started = time.perf_counter()
    try:
        profiler.runcall(timed_call, function, args, kwargs)
    except BaseException:
        # timed_call already suppresses API exceptions; keep profiling robust
        # for exotic callables without allowing diagnostic code to break a case.
        pass
    rows = []
    for (filename, line, name), (_, calls, own, cumulative, _) in pstats.Stats(profiler).stats.items():
        path = Path(filename).resolve()
        if not path.is_relative_to(root):
            continue
        rows.append({"path": path.relative_to(root).as_posix(), "line": line,
                     "function": name, "calls": calls, "self_seconds": own,
                     "cumulative_seconds": cumulative})
    elapsed = time.perf_counter() - started
    return {"profiled_wall_seconds": elapsed,
            "hotspots": sorted(rows, key=lambda row: (-row["cumulative_seconds"],
                                                       row["path"], row["line"], row["function"]))}


def run_manifest(path, *, profile=False, source_root=None):
    with open(path, encoding="utf-8") as source:
        workloads = json.load(source)
    if workloads.get("schema_version") != 1 or not isinstance(workloads.get("workloads"), list):
        raise ValueError("unsupported workload manifest")
    results = []
    retained = []
    for item in workloads["workloads"]:
        module = importlib.import_module(item["module"])
        function = getattr(module, item["function"])
        positional = decode(item.get("args", []))
        keywords = decode(item.get("kwargs", {}))
        projection = item.get("projection", [])
        encoded = outcome(function, positional, keywords, projection)
        retained.append(encoded)
        attribution = (profile_call(function, positional, keywords, source_root)
                       if profile and source_root else None)
        timer = timeit.Timer(lambda: timed_call(function, positional, keywords))
        for _ in range(3):
            timer.timeit(1)
        observation = importlib.import_module(item.get("native_observation_module", item["module"]))
        native_modules = native_extension_names(observation)
        counter_before = native_call_count()
        native_calls = [0]
        previous_profile = sys.getprofile()

        def observe_native_call(frame, event, argument):
            if event == "c_call" and getattr(argument, "__module__", None) in native_modules:
                native_calls[0] += 1
            if previous_profile is not None:
                previous_profile(frame, event, argument)

        sys.setprofile(observe_native_call)
        try:
            samples = [timer.timeit(number=1) * 1_000_000_000 for _ in range(9)]
        finally:
            sys.setprofile(previous_profile)
        counter_after = native_call_count()
        observed_calls = (counter_after - counter_before
                          if counter_before is not None and counter_after is not None
                          else native_calls[0])
        observed_per_invocation = (observed_calls // len(samples)
            if isinstance(observed_calls, int) and observed_calls % len(samples) == 0 else None)
        peak_rss = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        if platform.system() == "Linux":
            peak_rss *= 1024
        record = {"id": item["id"], "role": item["role"], "result": encoded,
                  "samples_ns": samples, "peak_rss_bytes": peak_rss}
        # Keep reference-baseline observations distinct from the call budget a
        # future PortLab candidate is expected to meet.  The reference wheel
        # normally has no PortLab extension, so its observed and expected
        # counts are both zero even when the candidate contract expects calls.
        extension_loaded = bool(native_modules)
        candidate_expected = (len(samples) * item.get("native_calls_per_call", 1)
                              if item.get("native_required", True) else 0)
        record["native_timed_calls"] = {
            "delta": observed_calls,
            "observed_calls_per_invocation": observed_per_invocation,
            "timed_invocations": len(samples),
            "expected": candidate_expected if extension_loaded else 0,
            "candidate_expected": candidate_expected,
            "candidate_calls_per_invocation": (item.get("native_calls_per_call", 1)
                if item.get("native_required", True) else 0),
            "extension_loaded": extension_loaded,
        }
        if attribution is not None:
            record["profile"] = attribution
        results.append(record)
    return {"results": results}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--package-root", required=True)
    parser.add_argument("--workload-file", required=True)
    parser.add_argument("--profile", action="store_true",
                        help="collect one cProfile attribution sample per public workload")
    args = parser.parse_args(argv)
    sys.path.insert(0, args.package_root)
    print(json.dumps(run_manifest(args.workload_file, profile=args.profile,
                                 source_root=args.package_root), sort_keys=True))


if __name__ == "__main__":
    main()
