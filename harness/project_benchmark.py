"""Run a frozen JSON workload in one reference or candidate interpreter."""
from __future__ import annotations

import argparse
import base64
import cProfile
import contextlib
from collections.abc import Iterator, Sequence
import importlib
import importlib.machinery
import inspect
import io
import json
import math
import os
from pathlib import Path
import pstats
import resource
import platform
import subprocess
import sys
import time
import timeit
import types
from collections import Counter
from functools import lru_cache

_HARNESS_ROOT = str(Path(__file__).resolve().parent.parent)
if _HARNESS_ROOT not in sys.path:
    sys.path.insert(0, _HARNESS_ROOT)
from harness.source_identity import collect_profile_rows, profile_metadata, sorted_frames

MAX_TIMING_BATCH_CALLS = 262_144
MAX_TIMING_BATCH_INPUT_BYTES = 128 * 1024 * 1024
MIN_TIMING_CALIBRATION_SECONDS = 0.25
DISCOVERY_TIMING_FLOORS = {"quick": 0.02, "full": 0.25}
OBSERVATION_POLICY_VERSION = 4
MAX_OBSERVATION_DEPTH = 64
MAX_OBSERVATION_VISITS = 100_000
MAX_OBSERVATION_BYTES = 16 * 1024 * 1024
_REFERENCE_TYPE = "portlab.reference"


class _ConsoleProbe(io.TextIOBase):
    """Count smoke-call output without retaining unbounded library text."""

    def __init__(self):
        self.characters = 0

    def write(self, value):
        self.characters += len(value)
        return len(value)

    def call(self, function, *args, **kwargs):
        with contextlib.redirect_stdout(self), contextlib.redirect_stderr(self):
            return function(*args, **kwargs)


def _bounded_shape(value):
    """Expose type and coarse size only; never retain or serialize user values."""
    name = f"{type(value).__module__}.{type(value).__qualname__}"
    size = None
    if type(value) in (str, bytes, bytearray, list, tuple, dict, set, frozenset):
        try:
            length = len(value)
            size = "0" if length == 0 else "1-8" if length <= 8 else "9-64" if length <= 64 else "65+"
        except Exception:
            pass
    shape = {"type": name, "size": size}
    if type(value) in (list, tuple):
        shape["items"] = sorted({f"{type(item).__module__}.{type(item).__qualname__}"
                                  for item in value[:8]})
    elif type(value) is dict:
        shape["keys"] = sorted({f"{type(item).__module__}.{type(item).__qualname__}"
                                for item in list(value)[:8]})
        shape["values"] = sorted({f"{type(item).__module__}.{type(item).__qualname__}"
                                  for item in list(value.values())[:8]})
    return shape


class DiscoveryInstrumentationError(RuntimeError):
    """Discovery instrumentation failed; this is not a library exception."""


def monitor_discovery_call(call, source_root):
    """Collect bounded call/count/type evidence with CPython's sys.monitoring."""
    monitoring = getattr(sys, "monitoring", None)
    if monitoring is None or not hasattr(monitoring, "events"):
        return call(), {"complete": False, "reason": "sys.monitoring-unavailable"}
    root = Path(source_root).resolve()
    functions, edges, entry_roots, argument_shapes, return_shapes = Counter(), Counter(), Counter(), {}, {}
    tool = None
    events = monitoring.events
    call_started = False

    @lru_cache(maxsize=8192)
    def source_path(filename):
        try:
            return Path(filename).resolve().relative_to(root).as_posix()
        except (OSError, ValueError):
            return None

    @lru_cache(maxsize=8192)
    def key(code):
        path = source_path(code.co_filename)
        return None if path is None else f"{path}::{code.co_qualname}:{code.co_firstlineno}"

    def start(code, _offset, *, _frame):
        identity = key(code)
        if identity is None or len(functions) >= 2000:
            return
        frame = _frame
        functions[identity] += 1
        caller = frame.f_back
        caller_identity = key(caller.f_code) if caller is not None else None
        if caller_identity is not None and len(edges) < 4000:
            edges[(caller_identity, identity)] += 1
        elif caller_identity is None:
            # A library function called from a workload fixture or public API
            # is an observed operation root. Keep these separate from internal
            # hot helpers so discovery can build operation-shaped tasks.
            entry_roots[identity] += 1
        if identity not in argument_shapes:
            values = {}
            for name, value in list(frame.f_locals.items())[:32]:
                if name not in {"self", "cls"}:
                    values[name] = _bounded_shape(value)
            argument_shapes[identity] = values

    def returned(code, _offset, value, *, _frame):
        identity = key(code)
        if identity is not None and identity not in return_shapes:
            return_shapes[identity] = _bounded_shape(value)

    def guarded(callback):
        def capture(*args):
            try:
                return callback(*args, _frame=sys._getframe(1))
            except Exception as error:
                raise DiscoveryInstrumentationError("discovery callback failed: " + str(error)) from error
        return capture

    try:
        for candidate in range(6):
            if monitoring.get_tool(candidate) is None:
                monitoring.use_tool_id(candidate, "portlab-discovery")
                tool = candidate
                break
        if tool is None:
            return call(), {"complete": False, "reason": "sys.monitoring-tool-ids-exhausted"}
        monitoring.register_callback(tool, events.PY_START, guarded(start))
        monitoring.register_callback(tool, events.PY_RETURN, guarded(returned))
        # Global events already cover library functions and methods. Never
        # enumerate module attributes or register local events on synthetic
        # extension shim code objects (CPython rejects those registrations).
        monitoring.set_events(tool, events.PY_START | events.PY_RETURN)
        call_started = True
        result = call()
    except Exception as error:
        if not call_started:
            raise DiscoveryInstrumentationError("discovery instrumentation setup failed: " + str(error)) from error
        raise
    finally:
        if tool is not None:
            try:
                monitoring.set_events(tool, events.NO_EVENTS)
                monitoring.register_callback(tool, events.PY_START, None)
                monitoring.register_callback(tool, events.PY_RETURN, None)
            finally:
                monitoring.free_tool_id(tool)
    return result, {"complete": True, "calls": dict(sorted(functions.items())),
        "entry_roots": dict(sorted(entry_roots.items())),
        "edges": [{"caller": left, "callee": right, "calls": count}
                   for (left, right), count in sorted(edges.items())],
        "arguments": {name: value for name, value in sorted(argument_shapes.items())},
        "returns": {name: value for name, value in sorted(return_shapes.items())}}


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
        requested = os.environ.get("PORTLAB_BENCHMARK_CPU")
        try:
            cpu = int(requested) if requested is not None else allowed[0]
        except ValueError:
            return {"available": True, "pinned": False, "cpus": allowed}
        if cpu not in allowed:
            return {"available": True, "pinned": False, "cpus": allowed}
        set_affinity(0, {cpu})
        actual = sorted(get_affinity(0))
        return {"available": True, "pinned": actual == [cpu], "cpus": actual}
    except OSError:
        return {"available": True, "pinned": False, "cpus": None}


class ObservationFailure(TypeError):
    """Structural observation stopped without omitting or inventing state."""

    def __init__(self, code, message):
        super().__init__(message)
        self.observation_code = code


class _ObservationBudget:
    def __init__(self):
        self.visits = 0
        self.bytes = 0


class _ObservationGraph:
    """Preorder ids for one snapshot. Only reference-cycle members are memoized."""

    def __init__(self):
        self.active = {}
        self.indexes = {}
        self.cyclic = set()
        self.next_index = 0

    def begin(self, identity):
        if identity in self.active:
            marking = False
            for seen in self.active:
                if seen == identity:
                    marking = True
                if marking:
                    self.cyclic.add(seen)
            return self.indexes[identity], True
        if identity in self.cyclic:
            return self.indexes[identity], True
        index = self.next_index
        self.next_index += 1
        self.indexes[identity] = index
        self.active[identity] = index
        return index, False

    def end(self, identity):
        self.active.pop(identity, None)


def _observation_error(error):
    payload = {"status": "observation_error",
               "class": f"{type(error).__module__}.{type(error).__qualname__}",
               "message": str(error)}
    code = getattr(error, "observation_code", None)
    if isinstance(code, str) and code:
        payload["observation_code"] = code
    return payload


def _charge_observation(budget, node, child_bytes):
    encoded = json.dumps(node, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    extra = len(encoded) - child_bytes
    if extra < 0:
        extra = 0
    budget.bytes += extra
    if budget.bytes > MAX_OBSERVATION_BYTES:
        raise ObservationFailure("size_limit", "workload result exceeds 16 MiB serialized observation")
    return len(encoded)


def _type_name(value):
    return f"{type(value).__module__}.{type(value).__qualname__}"


def _instance_dict(value):
    try:
        mapping = object.__getattribute__(value, "__dict__")
    except (AttributeError, TypeError):
        return None
    if mapping is None:
        return None
    if not isinstance(mapping, dict):
        raise ObservationFailure("unsupported_value", "result __dict__ is not a dictionary")
    return mapping


def _declared_slots(value):
    """Read public slot storage without calling properties or other descriptors."""
    declared = False
    fields = {}
    for cls in type(value).__mro__:
        if "__slots__" not in cls.__dict__:
            continue
        declared = True
        raw = cls.__dict__.get("__slots__")
        names = (raw,) if isinstance(raw, str) else raw
        if not isinstance(names, (list, tuple)):
            continue
        for name in names:
            if not isinstance(name, str) or not name or name.startswith("_") or name in fields:
                continue
            descriptor = cls.__dict__.get(name)
            if not isinstance(descriptor, types.MemberDescriptorType):
                continue
            try:
                fields[name] = descriptor.__get__(value, type(value))
            except AttributeError:
                continue
    return declared, fields


def _snapshot_fields(value):
    instance_dict = _instance_dict(value)
    declared, slots = _declared_slots(value)
    if instance_dict is None and not declared:
        type_name = _type_name(value)
        hint = ""
        if type_name == "builtins.generator" or type_name.endswith("iterator"):
            hint = "; set consume_result true or observe a concrete value"
        raise ObservationFailure("unsupported_value", f"unsupported result type: {type_name}{hint}")
    fields = {}
    if instance_dict is not None:
        for key, item in instance_dict.items():
            if not isinstance(key, str):
                raise ObservationFailure("unsupported_value", "result instance field name is not a string")
            if key.startswith("_"):
                continue
            fields[key] = item
    for name, item in slots.items():
        fields.setdefault(name, item)
    if not fields:
        raise ObservationFailure(
            "no_public_state",
            "result has no observable public state; provide a projection or scenario observer")
    return fields


def _reference(index, budget):
    node = {"type": _REFERENCE_TYPE, "value": index}
    return node, _charge_observation(budget, node, 0)


def _snapshot(value, graph, budget, depth):
    if depth >= MAX_OBSERVATION_DEPTH:
        raise ObservationFailure("depth_limit", "workload result exceeds observation depth 64")
    budget.visits += 1
    if budget.visits > MAX_OBSERVATION_VISITS:
        raise ObservationFailure("visit_limit", "workload result exceeds 100000 visited values")
    if value is None or type(value) in (str, bool, int):
        node = {"type": _type_name(value), "value": value}
        return node, _charge_observation(budget, node, 0)
    if type(value) is float:
        node = {"type": "builtins.float", "value": repr(value) if math.isfinite(value) else str(value)}
        return node, _charge_observation(budget, node, 0)
    if type(value) is bytes:
        node = {"type": "builtins.bytes", "value": base64.b64encode(value).decode("ascii")}
        return node, _charge_observation(budget, node, 0)
    if type(value) is bytearray:
        node = {"type": "builtins.bytearray", "value": base64.b64encode(value).decode("ascii")}
        return node, _charge_observation(budget, node, 0)
    if isinstance(value, type):
        node = {"type": "builtins.type", "value": f"{value.__module__}.{value.__qualname__}"}
        return node, _charge_observation(budget, node, 0)
    if isinstance(value, types.MethodDescriptorType):
        owner = getattr(value, "__objclass__", None)
        node = {"type": "builtins.method_descriptor", "value": {
            "owner": (f"{owner.__module__}.{owner.__qualname__}" if isinstance(owner, type) else None),
            "name": value.__name__,
        }}
        return node, _charge_observation(budget, node, 0)
    if isinstance(value, (types.FunctionType, types.MethodType, types.ModuleType)):
        raise ObservationFailure("callable", "callable and module results need an explicit observer")
    identity = id(value)
    index, repeated = graph.begin(identity)
    if repeated:
        return _reference(index, budget)
    try:
        child_bytes = 0
        if isinstance(value, (list, tuple)):
            payload = []
            for item in value:
                child, size = _snapshot(item, graph, budget, depth + 1)
                payload.append(child)
                child_bytes += size
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            # Some public value objects, including h11.Headers, intentionally
            # store all data in private slots while exposing a bounded sequence
            # interface. Snapshot that public interface rather than treating
            # the object as an opaque slot-only result.
            length = len(value)
            if length > MAX_OBSERVATION_VISITS - budget.visits:
                raise ObservationFailure("visit_limit", "workload result exceeds 100000 visited values")
            payload = []
            for index in range(length):
                child, size = _snapshot(value[index], graph, budget, depth + 1)
                payload.append(child)
                child_bytes += size
        elif isinstance(value, dict):
            payload = []
            for key, item in value.items():
                encoded_key, key_size = _snapshot(key, graph, budget, depth + 1)
                encoded_item, item_size = _snapshot(item, graph, budget, depth + 1)
                payload.append([encoded_key, encoded_item])
                child_bytes += key_size + item_size
        else:
            fields = _snapshot_fields(value)
            payload = {}
            for key in sorted(fields):
                child, size = _snapshot(fields[key], graph, budget, depth + 1)
                payload[key] = child
                child_bytes += size
        node = {"type": _type_name(value), "value": payload}
        if identity in graph.cyclic:
            node["id"] = index
        return node, _charge_observation(budget, node, child_bytes)
    finally:
        graph.end(identity)


def snapshot(value, active=None, budget=None, depth=0):
    graph = active if isinstance(active, _ObservationGraph) else _ObservationGraph()
    node, _size = _snapshot(value, graph, budget if budget is not None else _ObservationBudget(), depth)
    return node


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


def scenario_functions(scenario, module):
    if scenario.get("kind") == "operations":
        from harness.workload_operations import compile_operations
        return compile_operations(scenario, module.split(".")[0], decode)
    scenario_module = importlib.import_module(scenario["module"])
    return tuple(getattr(scenario_module, scenario[name]) for name in ("setup", "run", "observe"))


def _exception_outcome(error):
    known = ("pos", "lineno", "colno", "offset", "errno", "code", "filename")
    details = getattr(error, "__dict__", {})
    attributes = {key: details[key] for key in known
                  if isinstance(details, dict) and key in details and
                  type(details[key]) in (str, int, bool, float, type(None))}
    return {"status": "exception", "class": f"{type(error).__module__}.{type(error).__qualname__}",
            "message": str(error), "args": snapshot(error.args), "attributes": attributes}


def _warm_outcome(state, execute, observe, projection, consume_result, stop_capture):
    """Capture execution/consumption, then encode outputs outside the call budget."""
    try:
        result = execute(state)
        if observe is not None:
            result = reject_awaitable(result)
    except DiscoveryInstrumentationError:
        raise
    except Exception as error:
        stop_capture()
        return _exception_outcome(error)
    try:
        if consume_result and isinstance(result, Iterator):
            result = list(result)
    except DiscoveryInstrumentationError:
        raise
    except Exception as error:
        stop_capture()
        return _observation_error(error)
    finally:
        stop_capture()
    try:
        value = observe(result, state) if observe is not None else project(result, projection)
        # A projection can select an iterator inside a returned object. It is
        # observed, but run_batch does not consume that nested iterator.
        if observe is None and consume_result and isinstance(value, Iterator):
            value = list(value)
        return {"status": "return", "value": snapshot(reject_awaitable(value))}
    except DiscoveryInstrumentationError:
        raise
    except Exception as error:
        return _observation_error(error)


def _route_observation(calls, symbols, upstream, events):
    return {"protocol": "dispatch-observation-v1",
        "candidate_extension_entries": calls,
        "candidate_extension_symbols": dict(sorted(symbols.items())),
        "upstream_extension_symbols": dict(sorted(upstream.items())),
        "possible_upstream_replay": bool(calls and upstream),
        "marker_events": list(events),
        "result_selection": ("native_used" if any(event["event"] == "native_used" for event in events)
                             else "declined" if any(event["event"] == "declined" for event in events)
                             else "unknown-without-shim-marker"),
        "scope": "one untimed public invocation including configured result consumption"}


def outcome(function, args, kwargs, projection, consume_result=False):
    try:
        value = function(*args, **kwargs)
    except DiscoveryInstrumentationError:
        raise
    except Exception as error:
        # Compare structured location/code attributes as well as display text.
        # Many parsers and validators expose offsets that can silently change
        # while producing the same exception message.
        return _exception_outcome(error)
    try:
        value = reject_awaitable(project(value, projection))
        if consume_result and isinstance(value, Iterator):
            value = list(value)
        return {"status": "return", "value": snapshot(value)}
    except DiscoveryInstrumentationError:
        raise
    except Exception as error:
        return _observation_error(error)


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


def _seed_discovery():
    import random
    random.seed(731)
    try:
        import numpy
        numpy.random.seed(731)
    except ImportError:
        pass


def run_manifest(path, *, profile=False, source_root=None, reference_baseline=False,
                 mode="final", discovery_profile=False, discovery_tier="full",
                 batch_size_hint=None, minimum_batch_seconds=None):
    if mode not in {"smoke", "search", "final", "diagnostic", "discovery"}:
        raise ValueError("benchmark mode must be smoke, search, final, or discovery")
    if discovery_tier not in DISCOVERY_TIMING_FLOORS:
        raise ValueError("discovery tier must be quick or full")
    if batch_size_hint is not None and (type(batch_size_hint) is not int or batch_size_hint < 1):
        raise ValueError("batch-size hint must be a positive integer")
    if minimum_batch_seconds is None:
        minimum_batch_seconds = MIN_TIMING_CALIBRATION_SECONDS
    if type(minimum_batch_seconds) not in (int, float) or not 0 < minimum_batch_seconds <= 5:
        raise ValueError("minimum timing batch must be between zero and five seconds")
    with open(path, encoding="utf-8") as source:
        workloads = json.load(source)
    if workloads.get("schema_version") != 1 or not isinstance(workloads.get("workloads"), list):
        raise ValueError("unsupported workload manifest")
    results = []
    if mode == "discovery" or discovery_profile:
        _seed_discovery()
    for item in workloads["workloads"]:
        launch_started = time.perf_counter()
        module = importlib.import_module(item["module"])
        # Scenario workloads express the public call as validated operations
        # (for example ``Array(...).parse(payload)``).  Their ``function`` is
        # only a namespace label for attribution and may not exist on the
        # module itself.  Resolve it only for direct-call workloads.
        scenario = item.get("scenario")
        function = None if scenario else getattr(module, item["function"])
        def make_inputs():
            return decode(item.get("args", [])), decode(item.get("kwargs", {}))
        projection = item.get("projection", [])
        consume_result = item.get("consume_result", False)
        if type(consume_result) is not bool:
            raise ValueError("consume_result must be a boolean")
        if scenario:
            setup, run, observe = scenario_functions(scenario, item["module"])
            def make_state():
                args, kwargs = make_inputs()
                return reject_awaitable(setup(*args, **kwargs))
            execute = run
        else:
            make_state = make_inputs
            execute = lambda state: function(*state[0], **state[1])

        console = _ConsoleProbe() if mode == "smoke" else None
        if console is not None:
            original_state = make_state
            make_state = lambda: console.call(original_state)
            if scenario:
                original_execute = execute
                execute = lambda state: console.call(original_execute, state)

        smoke_native_calls = [0]
        smoke_native_symbols = {}
        smoke_upstream_native_symbols = {}
        smoke_observations = []
        route_events = []
        route_capture_active = [False]
        previous_route_marker = getattr(sys, "_portlab_route_marker", None)

        def mark_route(event, operation=""):
            if (route_capture_active[0] and event in
                    {"native_entry", "native_used", "declined", "fallback"} and
                    isinstance(operation, str) and len(operation) <= 120 and len(route_events) < 128):
                route_events.append({"event": event, "operation": operation})

        sys._portlab_route_marker = mark_route
        reference_native_symbols = {}
        discovery_evidence = None
        discovery_observation_seconds = 0.0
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
            namespace = item["module"].split(".")[0]

            def observe_smoke_native_call(frame, event, argument):
                if event == "c_call":
                    # A public wrapper may import its optional extension only
                    # after the call begins. Refresh the configured binary
                    # module set on every observed C entry so that a lazy
                    # PortLab import is not mislabeled as upstream native code.
                    smoke_native_modules.update(native_extension_names(smoke_observation))
                    origin = getattr(argument, "__module__", None)
                    name = getattr(argument, "__name__", type(argument).__name__)
                    if origin in smoke_native_modules:
                        smoke_native_calls[0] += 1
                        symbol = f"{origin}.{name}"
                        smoke_native_symbols[symbol] = smoke_native_symbols.get(symbol, 0) + 1
                    elif origin and (origin == namespace or origin.startswith(namespace + ".")):
                        loaded = sys.modules.get(origin)
                        if isinstance(getattr(loaded, "__loader__", None),
                                      importlib.machinery.ExtensionFileLoader):
                            symbol = f"{origin}.{name}"
                            smoke_upstream_native_symbols[symbol] = (
                                smoke_upstream_native_symbols.get(symbol, 0) + 1)
                    if reference_baseline:
                        origin = origin or type(getattr(argument, "__self__", None)).__module__
                        if origin == namespace or origin.startswith(namespace + "."):
                            loaded = sys.modules.get(origin)
                            if isinstance(getattr(loaded, "__loader__", None), importlib.machinery.ExtensionFileLoader):
                                symbol = f"{origin}.{name}"
                                reference_native_symbols[symbol] = reference_native_symbols.get(symbol, 0) + 1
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
                    if mode == "discovery" or discovery_profile:
                        for _ in range(2):
                            try:
                                warm = execute(make_state())
                                reject_awaitable(warm)
                            except Exception:
                                # Discovery workloads can intentionally exercise
                                # unsupported inputs. Their exception is captured
                                # by the outcome/timing paths below; warmup must
                                # not turn that valid behavior into a run failure.
                                pass
                    if mode == "smoke":
                        route_capture_active[0] = True
                        sys.setprofile(observe_smoke_native_call)
                    if discovery_profile:
                        observation_started = time.perf_counter()
                        result, discovery_evidence = monitor_discovery_call(
                            lambda: execute(initial_state), source_root or os.getcwd())
                        discovery_observation_seconds = time.perf_counter() - observation_started
                    else:
                        result = execute(initial_state)
                    reject_awaitable(result)
                except DiscoveryInstrumentationError:
                    raise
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
                            result = console.call(list, result) if console is not None else list(result)
                        encoded = {"status": "return", "value": snapshot(
                            reject_awaitable(console.call(observe, result, initial_state)
                                if console is not None else observe(result, initial_state)))}
                    except Exception as error:
                        encoded = _observation_error(error)
                finally:
                    if mode == "smoke":
                        route_capture_active[0] = False
                        sys.setprofile(smoke_previous_profile)
        else:
            positional, keywords = make_inputs()
            if mode == "discovery" or discovery_profile:
                for _ in range(2):
                    warm_args, warm_kwargs = make_inputs()
                    try:
                        reject_awaitable(function(*warm_args, **warm_kwargs))
                    except Exception:
                        # Match outcome() and timed_call(): exception-producing
                        # inputs remain measurable discovery workloads.
                        pass
            if mode == "smoke":
                route_capture_active[0] = True
                sys.setprofile(observe_smoke_native_call)
            try:
                if discovery_profile:
                    # Capture API exceptions inside monitoring so both the
                    # structured outcome and its discovery evidence survive.
                    observation_started = time.perf_counter()
                    encoded, discovery_evidence = monitor_discovery_call(
                        lambda: outcome(function, positional, keywords, projection, consume_result),
                        source_root or os.getcwd())
                    discovery_observation_seconds = time.perf_counter() - observation_started
                else:
                    encoded = (console.call(outcome, function, positional, keywords, projection, consume_result)
                               if console is not None else
                               outcome(function, positional, keywords, projection, consume_result))
            finally:
                if mode == "smoke":
                    route_capture_active[0] = False
                    sys.setprofile(smoke_previous_profile)
        if mode == "smoke":
            # Keep the initial invocation as correctness/setup evidence, but
            # bind recurring calls to repeated fresh-state warm invocations.
            # Final timing already warms the process during calibration.
            def capture_smoke(phase, value):
                smoke_observations.append({"phase": phase, "result": value,
                    "calls": smoke_native_calls[0], "symbols": dict(smoke_native_symbols),
                    "route_observation": _route_observation(smoke_native_calls[0],
                        smoke_native_symbols, smoke_upstream_native_symbols, route_events)})

            capture_smoke("initial", encoded)
            initial_reference_symbols = dict(reference_native_symbols)
            warm_counter = {"active": False, "before": None, "delta": None}
            def stop_smoke_capture():
                route_capture_active[0] = False
                sys.setprofile(smoke_previous_profile)
                if warm_counter["active"]:
                    warm_counter["active"] = False
                    after = native_call_count()
                    before = warm_counter["before"]
                    warm_counter["delta"] = (after - before
                        if type(after) is int and type(before) is int else None)

            for phase in ("warm-1", "warm-2"):
                warm_counter.update(active=False, before=None, delta=None)
                smoke_native_calls[0] = 0
                smoke_native_symbols.clear()
                smoke_upstream_native_symbols.clear()
                route_events.clear()
                try:
                    state = make_state()
                except Exception as error:
                    warm_result = {"status": "fixture_error",
                        "class": f"{type(error).__module__}.{type(error).__qualname__}",
                        "message": str(error)}
                else:
                    # Read outside profiling and stop before output observation,
                    # exactly matching the timed run_batch region. The fast
                    # counter must independently agree with real C entries.
                    warm_counter.update(active=True, before=native_call_count(), delta=None)
                    route_capture_active[0] = True
                    sys.setprofile(observe_smoke_native_call)
                    try:
                        warm_result = console.call(_warm_outcome, state, execute, observe if scenario else None,
                            projection, consume_result, stop_smoke_capture)
                    finally:
                        stop_smoke_capture()
                capture_smoke(phase, warm_result)
                smoke_observations[-1]["counter_delta"] = warm_counter["delta"]
            reference_native_symbols = initial_reference_symbols
        if console is not None and console.characters:
            # A return value alone cannot witness a CLI's output. Reject it
            # during screening instead of timing thousands of prints until
            # the subprocess output limit kills the entire library scan.
            encoded = {"status": "observation_error", "observation_code": "console-output-unobserved",
                       "message": "console output needs an explicit output observation contract"}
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
        input_bytes = len(json.dumps({"args": item.get("args", []),
                                      "kwargs": item.get("kwargs", {}), "scenario": scenario},
                                     separators=(",", ":")).encode("utf-8"))
        # Very short calls (especially rejected/fallback inputs) otherwise
        # cannot reach the calibration floor. They then poison otherwise valid
        # paired comparisons as incomplete because each workload has only a
        # tiny, noisy batch. Bound call count and per-workload serialized input memory while
        # allowing enough repetitions to measure fast APIs.
        batch_limit = max(1, min(MAX_TIMING_BATCH_CALLS,
                                 MAX_TIMING_BATCH_INPUT_BYTES // max(1, input_bytes)))
        batch = min(batch_size_hint, batch_limit) if batch_size_hint is not None else 1
        calibration_seconds = 0.0
        calibration_invocations = 0
        timing_batches = {"smoke": 0, "search": 3, "final": 9,
                          "diagnostic": 3, "discovery": 1}[mode]
        timing_floor = (DISCOVERY_TIMING_FLOORS[discovery_tier]
                        if mode == "discovery" else minimum_batch_seconds)
        if mode != "smoke":
            while True:
                states = [make_state() for _ in range(batch)]
                calibration_seconds = timeit.Timer(lambda: run_batch(states)).timeit(number=1)
                calibration_invocations += batch
                if calibration_seconds >= timing_floor or batch >= batch_limit:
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
        native_symbols = {} if mode != "smoke" else smoke_native_symbols
        upstream_native_symbols = {} if mode != "smoke" else smoke_upstream_native_symbols
        previous_profile = sys.getprofile()

        def observe_native_call(frame, event, argument):
            if event == "c_call":
                # The untimed route probe can itself trigger a lazy extension
                # import. Re-resolve the configured binary before classifying
                # each native call; timed batches then use its fast counter.
                native_modules.update(native_extension_names(observation))
                origin = getattr(argument, "__module__", None)
                name = getattr(argument, "__name__", type(argument).__name__)
                if origin in native_modules:
                    native_calls[0] += 1
                    symbol = f"{origin}.{name}"
                    native_symbols[symbol] = native_symbols.get(symbol, 0) + 1
                elif origin and (origin == item["module"].split(".")[0] or
                                 origin.startswith(item["module"].split(".")[0] + ".")):
                    loaded = sys.modules.get(origin)
                    if isinstance(getattr(loaded, "__loader__", None),
                                  importlib.machinery.ExtensionFileLoader):
                        symbol = f"{origin}.{name}"
                        upstream_native_symbols[symbol] = upstream_native_symbols.get(symbol, 0) + 1
            if previous_profile is not None:
                previous_profile(frame, event, argument)

        # Provenance observation runs separately from timing so no Python
        # profile callback contaminates candidate or reference measurements.
        if mode != "smoke":
            probe_state = make_state()
            route_capture_active[0] = True
            sys.setprofile(observe_native_call)
            try:
                run_batch([probe_state])
            finally:
                route_capture_active[0] = False
                sys.setprofile(previous_profile)
        samples = []
        benchmark_launch_seconds = time.perf_counter() - launch_started
        counter_deltas = []
        for _ in range(timing_batches):
            states = [make_state() for _ in range(batch)]
            counter_before = native_call_count()
            seconds = timeit.Timer(lambda: run_batch(states)).timeit(number=1)
            counter_after = native_call_count()
            counter_deltas.append(counter_after - counter_before
                if counter_before is not None and counter_after is not None else None)
            samples.append(seconds * 1_000_000_000 / batch)
        raw_counter_delta = (sum(counter_deltas) if counter_deltas and
                             all(delta is not None for delta in counter_deltas) else None)
        batch_aligned = raw_counter_delta is None or raw_counter_delta % batch == 0
        if mode == "smoke":
            observed_calls = native_calls[0]
            batch_aligned = True
        else:
            observed_calls = (raw_counter_delta // batch if raw_counter_delta is not None and batch_aligned
                              else 0 if not native_modules else None)
        observed_per_invocation = (native_calls[0] if mode == "smoke" else
            observed_calls // len(samples) if samples and isinstance(observed_calls, int) and
            observed_calls % len(samples) == 0 else None)
        peak_rss = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        if platform.system() == "Linux":
            peak_rss *= 1024
        record = {"id": item["id"], "role": item["role"], "result": encoded,
                  "samples_ns": samples, "peak_rss_bytes": peak_rss,
                  "benchmark_launch_seconds": benchmark_launch_seconds,
                  "measurement_mode": mode,
                  "timing_batch_size": batch,
                  "timing_calibration_seconds": calibration_seconds,
                  "minimum_batch_seconds": timing_floor,
                  "discovery_observation_seconds": discovery_observation_seconds,
                  "timing_calibration_api_invocations": calibration_invocations,
                  "timing_api_invocations": timing_batches * batch,
                  "discovery_tier": discovery_tier if mode == "discovery" else None,
                  "api_invocation_counts": {
                      "warmup": 2 if mode == "discovery" or discovery_profile else 0,
                      "outcome_observation": 3 if mode == "smoke" else 1,
                      "cprofile": 1 if profile and source_root else 0,
                      "native_call_observation": 1 if mode != "smoke" else 0,
                      "calibration": calibration_invocations,
                      "timed": timing_batches * batch},
                  "timing_target_met": (mode == "smoke" or
                      calibration_seconds >= timing_floor)}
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
            "symbols": dict(sorted(native_symbols.items())),
            "extension_loaded": extension_loaded,
            "timing_batch_aligned": batch_aligned,
        }
        route_observation = _route_observation(native_calls[0], native_symbols,
                                               upstream_native_symbols, route_events)
        if mode == "smoke":
            record["native_accounting_protocol"] = "cold-warm-v1"
            record["smoke_observations"] = [{"phase": item["phase"], "result": item["result"],
                "native_timed_calls": {**record["native_timed_calls"], "delta": item["calls"],
                    "observed_calls_per_invocation": item["calls"], "symbols": item["symbols"],
                    **({"counter_protocol": "entry-counter-v1", "counter_delta": item["counter_delta"]}
                       if "counter_delta" in item else {})},
                "route_observation": item["route_observation"]} for item in smoke_observations]
            record["native_timed_calls"] = dict(record["smoke_observations"][-1]["native_timed_calls"])
        record["native_exports"] = sorted({f"{name}.{key}" for name in native_modules
            for key, value in vars(sys.modules[name]).items() if callable(value)})
        record["route_observation"] = route_observation
        if attribution is not None:
            record["profile"] = attribution
        if mode == "smoke" and reference_baseline:
            record["reference_native_symbols"] = reference_native_symbols
        if discovery_profile:
            record["discovery_profile"] = {**(discovery_evidence or {
                "complete": False, "reason": "call-not-observed"}),
                "instrumentation": "sys.monitoring", "seed": 731}
        if getattr(sys, "_portlab_route_marker", None) is mark_route:
            if previous_route_marker is None:
                delattr(sys, "_portlab_route_marker")
            else:
                sys._portlab_route_marker = previous_route_marker
        results.append(record)
    return {"results": results}


def discovery_timed_region(run_batch, states, seconds=2.1):
    """Keep the sampled function name stable for py-spy's timed window."""
    started = time.perf_counter()
    while True:
        run_batch(states)
        if time.perf_counter() - started >= seconds:
            break


def run_discovery_sample(path, seconds=2.1, count_output=None):
    """Run only the short sampled window so py-spy does not trace calibration."""
    _seed_discovery()
    with open(path, encoding="utf-8") as source:
        workloads = json.load(source)
    counts = {}
    for item in workloads.get("workloads", []):
        module = importlib.import_module(item["module"])
        scenario = item.get("scenario")
        function = None if scenario else getattr(module, item["function"])
        def make_inputs(item=item):
            return decode(item.get("args", [])), decode(item.get("kwargs", {}))
        if scenario:
            setup, run, _observe = scenario_functions(scenario, item["module"])
            def make_state(setup=setup, make_inputs=make_inputs):
                args, kwargs = make_inputs()
                return reject_awaitable(setup(*args, **kwargs))
            execute = run
        else:
            make_state = make_inputs
            def execute(state, function=function):
                return function(*state[0], **state[1])
        calls = [0]
        def run_batch(states, execute=execute, consume_result=item.get("consume_result", False)):
            for state in states:
                calls[0] += 1
                try:
                    value = execute(state)
                    reject_awaitable(value)
                    if consume_result and isinstance(value, Iterator):
                        for _ in value:
                            pass
                except Exception:
                    pass
        try:
            states = [make_state()]
        except Exception:
            continue
        if scenario:
            # A stateful invocation consumes its state. Rebuild between batches
            # outside the sampled region so setup receives no acceleration credit.
            started = time.perf_counter()
            while time.perf_counter() - started < seconds:
                states = [make_state() for _ in range(64)]
                discovery_timed_region(run_batch, states, 0)
        else:
            discovery_timed_region(run_batch, states, seconds)
        counts[item["id"]] = calls[0]
    if count_output:
        Path(count_output).write_text(json.dumps({"api_invocations": counts}, sort_keys=True))


def sample_discovery_with_py_spy(py_spy, output, package_root, workload_file, reference_baseline,
                                 seconds=2.1):
    """Sample a bounded library window, excluding startup and calibration."""
    command = [sys.executable, "-I", str(Path(__file__).resolve()),
               "--package-root", package_root, "--workload-file", workload_file,
               "--mode", "discovery", "--discovery-sample-only",
               "--discovery-sample-seconds", str(seconds),
               "--discovery-sample-count-output", output + ".counts.json"]
    if reference_baseline:
        command.append("--reference-baseline")
    subprocess.run([py_spy, "record", "--format", "raw", "--rate", "500", "--native",
                    "--output", output, "--duration", str(int(seconds) + 2), "--", *command],
                   timeout=20, check=False)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--package-root", required=True)
    parser.add_argument("--workload-file", required=True)
    parser.add_argument("--profile", action="store_true",
                        help="collect one cProfile attribution sample per public workload")
    parser.add_argument("--discovery-profile", action="store_true",
                        help="collect bounded sys.monitoring call, edge, and type-shape evidence")
    parser.add_argument("--mode", choices=("smoke", "search", "final", "diagnostic", "discovery"),
                        default="final")
    parser.add_argument("--discovery-tier", choices=tuple(DISCOVERY_TIMING_FLOORS), default="full")
    parser.add_argument("--batch-size-hint", type=int)
    parser.add_argument("--minimum-batch-seconds", type=float)
    parser.add_argument("--reference-baseline", action="store_true",
                        help="allow the configured candidate extension observer to be absent")
    parser.add_argument("--result-file",
                        help="write the JSON result here as well as stdout")
    parser.add_argument("--py-spy")
    parser.add_argument("--py-spy-output")
    parser.add_argument("--discovery-sample-only", action="store_true")
    parser.add_argument("--discovery-sample-count-output")
    parser.add_argument("--discovery-capture-only", action="store_true",
                        help="retry only a sampler capture without repeating timing or observation")
    parser.add_argument("--discovery-sample-seconds", type=float, default=2.1,
                        help="bounded target window for a discovery sampler capture")
    args = parser.parse_args(argv)
    if not 0.5 <= args.discovery_sample_seconds <= 8.1:
        parser.error("discovery sample window must be between 0.5 and 8.1 seconds")
    if args.discovery_tier != "full" and args.mode != "discovery":
        parser.error("discovery tiers require discovery mode")
    if args.discovery_capture_only and (args.mode != "discovery" or
            args.discovery_sample_only or not args.py_spy or not args.py_spy_output):
        parser.error("capture-only requires discovery mode and sampler paths")
    sys.path.insert(0, args.package_root)
    if args.discovery_sample_only:
        run_discovery_sample(args.workload_file, args.discovery_sample_seconds,
                             args.discovery_sample_count_output)
        return 0
    environment = pin_benchmark_process()
    if args.discovery_capture_only:
        sample_discovery_with_py_spy(args.py_spy, args.py_spy_output, args.package_root,
                                     args.workload_file, args.reference_baseline,
                                     args.discovery_sample_seconds)
        return 0
    result = run_manifest(args.workload_file, profile=args.profile,
                          source_root=args.package_root,
                          reference_baseline=args.reference_baseline,
                          mode=args.mode, discovery_profile=args.discovery_profile,
                          discovery_tier=args.discovery_tier,
                          batch_size_hint=args.batch_size_hint,
                          minimum_batch_seconds=args.minimum_batch_seconds)
    result["benchmark_environment"] = {"cpu_affinity": environment}
    text = json.dumps(result, sort_keys=True)
    if args.result_file:
        Path(args.result_file).write_text(text)
    if args.py_spy and args.py_spy_output:
        try:
            sample_discovery_with_py_spy(args.py_spy, args.py_spy_output, args.package_root,
                                         args.workload_file, args.reference_baseline,
                                         args.discovery_sample_seconds)
        except (OSError, subprocess.SubprocessError):
            pass
    print(text)


if __name__ == "__main__":
    main()
