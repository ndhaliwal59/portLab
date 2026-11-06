"""Run a frozen JSON workload in one reference or candidate interpreter."""
from __future__ import annotations

import argparse
import base64
import importlib
import json
import math
import resource
import sys
import time
import timeit


def snapshot(value, active=None):
    active = set() if active is None else active
    if value is None or type(value) in (str, bool, int):
        return {"type": f"{type(value).__module__}.{type(value).__qualname__}", "value": value}
    if type(value) is float:
        return {"type": "builtins.float", "value": repr(value) if math.isfinite(value) else str(value)}
    if type(value) is bytes:
        return {"type": "builtins.bytes", "value": base64.b64encode(value).decode("ascii")}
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


def native_call_count(module):
    native = getattr(module, "_native", None)
    counter = getattr(native, "fast_call_count", None)
    return counter() if callable(counter) else None


def run_manifest(path):
    with open(path, encoding="utf-8") as source:
        workloads = json.load(source)
    if workloads.get("schema_version") != 1 or not isinstance(workloads.get("workloads"), list):
        raise ValueError("unsupported workload manifest")
    results = []
    retained = []
    for item in workloads["workloads"]:
        module = importlib.import_module(item["module"])
        function = getattr(module, item["function"])
        positional = item.get("args", [])
        keywords = item.get("kwargs", {})
        result = function(*positional, **keywords)
        retained.append(result)
        encoded = snapshot(result)
        timer = timeit.Timer(lambda: function(*positional, **keywords))
        for _ in range(3):
            timer.timeit(1)
        native_before = native_call_count(module)
        samples = [timer.timeit(number=1) * 1_000_000_000 for _ in range(9)]
        native_after = native_call_count(module)
        record = {"id": item["id"], "role": item["role"], "result": encoded,
                  "samples_ns": samples,
                  "peak_rss_bytes": int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)}
        if native_before is not None and native_after is not None:
            record["native_timed_calls"] = {"before": native_before, "after": native_after,
                                             "delta": native_after - native_before,
                                             "expected": len(samples)}
        results.append(record)
    return {"results": results}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--package-root", required=True)
    parser.add_argument("--workload-file", required=True)
    args = parser.parse_args(argv)
    sys.path.insert(0, args.package_root)
    print(json.dumps(run_manifest(args.workload_file), sort_keys=True))


if __name__ == "__main__":
    main()
