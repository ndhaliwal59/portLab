"""Run a frozen JSON workload in one reference or candidate interpreter."""
from __future__ import annotations

import argparse
import base64
import cProfile
from collections.abc import Iterator
import importlib
import importlib.machinery
import inspect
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

_HARNESS_ROOT = str(Path(__file__).resolve().parent.parent)
if _HARNESS_ROOT not in sys.path:
    sys.path.insert(0, _HARNESS_ROOT)
from harness.source_identity import collect_profile_rows, profile_metadata, sorted_frames

MAX_TIMING_BATCH_CALLS = 262_144
MAX_TIMING_BATCH_INPUT_BYTES = 128 * 1024 * 1024
MIN_TIMING_CALIBRATION_SECONDS = 0.25


def pin_benchmark_process():
    """Pin a Linux benchmark worker to one allowed CPU and report the result."""
    get_affinity = getattr(os, "sched_getaffinity", None)
    set_affinity = getattr(os, "sched_setaffinity", None)
    if get_affinity is None or set_affinity is None:
        return {"available": False, "pinned": False, "cpus": None}
    try:
        allowed = sorted(get_affinity(0))
        if not allowed:
            return {"available": True, "pinned": False, "cpus": []}
        cpu = allowed[0]
        set_affinity(0, {cpu})
        actual = sorted(get_affinity(0))
        return {"available": True, "pinned": actual == [cpu], "cpus": actual}
    except OSError:
        return {"available": True, "pinned": False, "cpus": None}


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
            type_name = f"{type(value).__module__}.{type(value).__qualname__}"
            hint = ""
            if type_name == "builtins.generator" or type_name.endswith("iterator"):
                hint = "; set consume_result true or observe a concrete value"
            raise TypeError(f"unsupported result type: {type_name}{hint}")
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
        if set(value) == {"$portlab", "base64"} and value["$portlab"] == "bytearray":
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


def reject_awaitable(value):
    if inspect.isawaitable(value):
        close = getattr(value, "close", None)
        if callable(close):
            close()
        raise TypeError("asynchronous workloads are outside the synchronous scenario contract")
    return value


def outcome(function, args, kwargs, projection, consume_result=False):
    try:
        value = function(*args, **kwargs)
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
    try:
        value = reject_awaitable(project(value, projection))
        if consume_result and isinstance(value, Iterator):
            value = list(value)
        return {"status": "return", "value": snapshot(value)}
    except Exception as error:
        return {"status": "observation_error",
                "class": f"{type(error).__module__}.{type(error).__qualname__}",
                "message": str(error)}


def timed_call(function, args, kwargs, consume_result=False):
    try:
        value = function(*args, **kwargs)
        reject_awaitable(value)
        if consume_result and isinstance(value, Iterator):
            for _ in value:
                pass
    except Exception:
        # Invalid and fallback workloads remain timed without aborting the process.
        pass


def profile_call(function, args, kwargs, source_root, consume_result=False):
    """Attribute one public call to Python source files in the installed project.

    This is diagnostic evidence only; the independent unprofiled samples remain
    the denominator used for workload-level estimates and acceptance.
    """
    root = Path(source_root).resolve()
    profiler = cProfile.Profile()
    started = time.perf_counter()
    try:
        profiler.runcall(timed_call, function, args, kwargs, consume_result)
    except BaseException:
        # timed_call already suppresses API exceptions; keep profiling robust
        # for exotic callables without allowing diagnostic code to break a case.
        pass
    elapsed = time.perf_counter() - started
    collected = collect_profile_rows(pstats.Stats(profiler), root=root)
    rows = sorted_frames(collected["hotspots"])
    payload = {"profiled_wall_seconds": elapsed, "hotspots": rows,
               "profile_total_seconds": collected["profile_total_seconds"]}
    payload.update(profile_metadata("workload"))
    return payload


def run_manifest(path, *, profile=False, source_root=None, reference_baseline=False,
                 mode="final"):
    if mode not in {"smoke", "search", "final"}:
        raise ValueError("benchmark mode must be smoke, search, or final")
    with open(path, encoding="utf-8") as source:
        workloads = json.load(source)
    if workloads.get("schema_version") != 1 or not isinstance(workloads.get("workloads"), list):
        raise ValueError("unsupported workload manifest")
    results = []
    for item in workloads["workloads"]:
        module = importlib.import_module(item["module"])
        function = getattr(module, item["function"])
        def make_inputs():
            return decode(item.get("args", [])), decode(item.get("kwargs", {}))
        projection = item.get("projection", [])
        consume_result = item.get("consume_result", False)
        if type(consume_result) is not bool:
            raise ValueError("consume_result must be a boolean")
        scenario = item.get("scenario")
        if scenario:
            scenario_module = importlib.import_module(scenario["module"])
            setup = getattr(scenario_module, scenario["setup"])
            run = getattr(scenario_module, scenario["run"])
            observe = getattr(scenario_module, scenario["observe"])
            def make_state():
                args, kwargs = make_inputs()
                return reject_awaitable(setup(*args, **kwargs))
            execute = run
        else:
            make_state = make_inputs
            execute = lambda state: function(*state[0], **state[1])

        smoke_native_calls = [0]
        if mode == "smoke":
            observation_name = item.get("native_observation_module", item["module"])
            try:
                smoke_observation = importlib.import_module(observation_name)
            except ModuleNotFoundError as error:
                configured = os.environ.get("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME")
                if (not reference_baseline or observation_name != configured or
                        error.name != observation_name):
                    raise
                smoke_observation = module
            smoke_native_modules = native_extension_names(smoke_observation)
            smoke_previous_profile = sys.getprofile()

            def observe_smoke_native_call(frame, event, argument):
                if event == "c_call" and getattr(argument, "__module__", None) in smoke_native_modules:
                    smoke_native_calls[0] += 1
                if smoke_previous_profile is not None:
                    smoke_previous_profile(frame, event, argument)

        # Setup and observation happen outside the timed region. Each call in
        # a calibrated batch gets its own deterministic state.
        if scenario:
            try:
                initial_state = make_state()
            except Exception as error:
                encoded = {"status": "fixture_error",
                           "class": f"{type(error).__module__}.{type(error).__qualname__}",
                           "message": str(error)}
            else:
                try:
                    if mode == "smoke":
                        sys.setprofile(observe_smoke_native_call)
                    result = execute(initial_state)
                    reject_awaitable(result)
                except Exception as error:
                    known = ("pos", "lineno", "colno", "offset", "errno", "code", "filename")
                    details = getattr(error, "__dict__", {})
                    attributes = {key: details[key] for key in known
                                  if isinstance(details, dict) and key in details and
                                  type(details[key]) in (str, int, bool, float, type(None))}
                    encoded = {"status": "exception",
                               "class": f"{type(error).__module__}.{type(error).__qualname__}",
                               "message": str(error), "args": snapshot(error.args),
                               "attributes": attributes}
                else:
                    try:
                        if consume_result and isinstance(result, Iterator):
                            result = list(result)
                        encoded = {"status": "return", "value": snapshot(
                            reject_awaitable(observe(result, initial_state)))}
                    except Exception as error:
                        encoded = {"status": "observation_error",
                                   "class": f"{type(error).__module__}.{type(error).__qualname__}",
                                   "message": str(error)}
                finally:
                    if mode == "smoke":
                        sys.setprofile(smoke_previous_profile)
        else:
            positional, keywords = make_inputs()
            if mode == "smoke":
                sys.setprofile(observe_smoke_native_call)
            try:
                encoded = outcome(function, positional, keywords, projection, consume_result)
            finally:
                if mode == "smoke":
                    sys.setprofile(smoke_previous_profile)
        if profile and source_root:
            state = make_state()
            attribution = profile_call(lambda: execute(state), (), {}, source_root, consume_result)
        else:
            attribution = None
        def run_batch(states):
            for state in states:
                try:
                    value = execute(state)
                    reject_awaitable(value)
                    if consume_result and isinstance(value, Iterator):
                        for _ in value:
                            pass
                except Exception:
                    pass
        batch = 1
        input_bytes = len(json.dumps({"args": item.get("args", []),
                                      "kwargs": item.get("kwargs", {})},
                                     separators=(",", ":")).encode("utf-8"))
        # Very short calls (especially rejected/fallback inputs) otherwise
        # cannot reach the calibration floor. They then poison otherwise valid
        # paired comparisons as incomplete because each workload has only a
        # tiny, noisy batch. Bound call count and per-workload serialized input memory while
        # allowing enough repetitions to measure fast APIs.
        batch_limit = max(1, min(MAX_TIMING_BATCH_CALLS,
                                 MAX_TIMING_BATCH_INPUT_BYTES // max(1, input_bytes)))
        calibration_seconds = 0.0
        timing_batches = {"smoke": 0, "search": 3, "final": 9}[mode]
        if mode != "smoke":
            while True:
                states = [make_state() for _ in range(batch)]
                calibration_seconds = timeit.Timer(lambda: run_batch(states)).timeit(number=1)
                if calibration_seconds >= MIN_TIMING_CALIBRATION_SECONDS or batch >= batch_limit:
                    break
                batch = min(batch * 2, batch_limit)
        observation_name = item.get("native_observation_module", item["module"])
        try:
            observation = importlib.import_module(observation_name)
        except ModuleNotFoundError as error:
            # Frozen workloads describe the candidate's native observer. A
            # reference wheel is expected not to contain PortLab's extension,
            # so its baseline still measures Python behavior and records zero
            # observed native calls. Keep candidate runs strict, and only
            # tolerate absence of the exact configured extension module (not
            # a missing dependency raised while importing it).
            configured = os.environ.get("PORTLAB_NATIVE_EXTENSION_IMPORT_NAME")
            if (not reference_baseline or observation_name != configured or
                    error.name != observation_name):
                raise
            observation = module
        native_modules = native_extension_names(observation)
        native_calls = [0] if mode != "smoke" else smoke_native_calls
        previous_profile = sys.getprofile()

        def observe_native_call(frame, event, argument):
            if event == "c_call" and getattr(argument, "__module__", None) in native_modules:
                native_calls[0] += 1
            if previous_profile is not None:
                previous_profile(frame, event, argument)

        # Provenance observation runs separately from timing so no Python
        # profile callback contaminates candidate or reference measurements.
        if mode != "smoke":
            probe_state = make_state()
            sys.setprofile(observe_native_call)
            try:
                run_batch([probe_state])
            finally:
                sys.setprofile(previous_profile)
        samples = []
        counter_before = native_call_count()
        for _ in range(timing_batches):
            states = [make_state() for _ in range(batch)]
            seconds = timeit.Timer(lambda: run_batch(states)).timeit(number=1)
            samples.append(seconds * 1_000_000_000 / batch)
        counter_after = native_call_count()
        raw_counter_delta = (counter_after - counter_before
                             if counter_before is not None and counter_after is not None else None)
        batch_aligned = raw_counter_delta is None or raw_counter_delta % batch == 0
        if mode == "smoke":
            observed_calls = native_calls[0]
            batch_aligned = True
        else:
            observed_calls = (raw_counter_delta // batch if raw_counter_delta is not None and batch_aligned
                              else native_calls[0] * len(samples) if raw_counter_delta is None else None)
        observed_per_invocation = (native_calls[0] if mode == "smoke" else
            observed_calls // len(samples) if samples and isinstance(observed_calls, int) and
            observed_calls % len(samples) == 0 else None)
        peak_rss = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        if platform.system() == "Linux":
            peak_rss *= 1024
        record = {"id": item["id"], "role": item["role"], "result": encoded,
                  "samples_ns": samples, "peak_rss_bytes": peak_rss,
                  "measurement_mode": mode,
                  "timing_batch_size": batch,
                  "timing_calibration_seconds": calibration_seconds,
                  "timing_target_met": (mode == "smoke" or
                      calibration_seconds >= MIN_TIMING_CALIBRATION_SECONDS)}
        # Keep reference-baseline observations distinct from the call budget a
        # future PortLab candidate is expected to meet.  The reference wheel
        # normally has no PortLab extension, so its observed and expected
        # counts are both zero even when the candidate contract expects calls.
        extension_loaded = bool(native_modules)
        candidate_calls_per_invocation = (item.get("native_calls_per_call", 1)
                                          if item.get("native_required", True) else 0)
        candidate_expected = ((1 if mode == "smoke" else len(samples)) * candidate_calls_per_invocation
                              if item.get("native_required", True) else 0)
        record["native_timed_calls"] = {
            "delta": observed_calls,
            "observed_calls_per_invocation": observed_per_invocation,
            "timed_invocations": 1 if mode == "smoke" else len(samples),
            "expected": candidate_expected if extension_loaded else 0,
            "candidate_expected": candidate_expected,
            "candidate_calls_per_invocation": candidate_calls_per_invocation,
            "extension_loaded": extension_loaded,
            "timing_batch_aligned": batch_aligned,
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
    parser.add_argument("--mode", choices=("smoke", "search", "final"), default="final")
    parser.add_argument("--reference-baseline", action="store_true",
                        help="allow the configured candidate extension observer to be absent")
    args = parser.parse_args(argv)
    sys.path.insert(0, args.package_root)
    environment = pin_benchmark_process()
    result = run_manifest(args.workload_file, profile=args.profile,
                          source_root=args.package_root,
                          reference_baseline=args.reference_baseline,
                          mode=args.mode)
    result["benchmark_environment"] = {"cpu_affinity": environment}
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
