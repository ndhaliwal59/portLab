"""Trusted benchmark workloads; run in an isolated interpreter, never model code."""
from __future__ import annotations
import argparse
import cProfile
import gc
import hashlib
import importlib
import ipaddress
import json
from pathlib import Path
import pstats
import random
import sys
import timeit

from .oracle import decode, encode


def case(name, function, *args):
    return {"name": name, "function": function, "args": list(args)}


VALUE = 0x001122AABBCC
WORDS = {"$tuple": [0, 17, 34, 170, 187, 204]}
BITS = "00000000-00010001-00100010-10101010-10111011-11001100"
BIN = "0b" + format(VALUE, "048b")
EUI48 = [
    case("valid_str/first-format", "valid_str", "00:11:22:aa:bb:cc"),
    case("valid_str/cisco", "valid_str", "0011.22aa.bbcc"),
    case("valid_str/bare", "valid_str", "001122AABBCC"),
    case("valid_str/invalid", "valid_str", "invalid-mac"),
    case("valid_str/non-string", "valid_str", None),
    case("str_to_int/colon", "str_to_int", "00:11:22:aa:bb:cc"),
    case("str_to_int/cisco", "str_to_int", "0011.22aa.bbcc"),
    case("str_to_int/bare", "str_to_int", "001122AABBCC"),
    case("str_to_int/invalid", "str_to_int", "invalid-mac"),
    case("int_to_str/default", "int_to_str", VALUE),
    *[case("int_to_str/" + d, "int_to_str", VALUE, {"$dialect": d})
      for d in ("mac_unix", "mac_cisco", "mac_bare", "mac_pgsql")],
    case("int_to_str/custom", "int_to_str", VALUE,
         {"$dialect": "mac_unix", "attrs": {"word_sep": "~", "word_fmt": "%.2x"}}),
    case("int_to_packed/typical", "int_to_packed", VALUE),
    case("int_to_packed/max", "int_to_packed", (1 << 48) - 1),
    case("int_to_packed/out-of-range", "int_to_packed", 1 << 48),
    case("packed_to_int/typical", "packed_to_int", {"$bytes": "ABEi qrvM".replace(" ", "")}),
    case("packed_to_int/short", "packed_to_int", {"$bytes": "AA=="}),
    case("valid_words/typical", "valid_words", WORDS),
    case("int_to_words/typical", "int_to_words", VALUE),
    case("int_to_words/max", "int_to_words", (1 << 48) - 1),
    case("words_to_int/typical", "words_to_int", WORDS),
    case("valid_bits/typical", "valid_bits", BITS),
    case("bits_to_int/typical", "bits_to_int", BITS),
    case("int_to_bits/typical", "int_to_bits", VALUE),
    case("valid_bin/typical", "valid_bin", BIN),
    case("int_to_bin/typical", "int_to_bin", VALUE),
    case("bin_to_int/typical", "bin_to_int", BIN),
]

def _ip_strings(version, values):
    address = ipaddress.IPv4Address if version == 4 else ipaddress.IPv6Address
    return [str(address(value)) for value in values]


CIDR_MERGE = [
    case("cidr_merge/small-mixed", "cidr_merge", [
        "192.0.2.1", "192.0.2.0/31", "2001:db8::1", "2001:db8::/127", "192.0.2.1"]),
    case("cidr_merge/adjacent-256", "cidr_merge",
         _ip_strings(4, range(int(ipaddress.IPv4Address("10.20.0.0")),
                              int(ipaddress.IPv4Address("10.20.1.0"))))),
    case("cidr_merge/sparse-512", "cidr_merge",
         _ip_strings(4, (int(ipaddress.IPv4Address("198.18.0.0")) + 2 * i for i in range(512)))),
    case("cidr_merge/overlapping-256", "cidr_merge",
         [f"10.30.0.{i}/32" for i in range(256)]),
    case("cidr_merge/ipv6-sparse-128", "cidr_merge",
         _ip_strings(6, (int(ipaddress.IPv6Address("2001:db8::")) + 2 * i for i in range(128)))),
]
SUITES = {"netaddr.strategy.eui48": EUI48, "netaddr.ip": CIDR_MERGE}


def suite(module):
    if module not in SUITES:
        raise ValueError(f"no reviewed performance workload for {module}")
    return SUITES[module]


def suite_hash(module):
    return hashlib.sha256(json.dumps(suite(module), sort_keys=True).encode()).hexdigest()


def invoke(function, args):
    try:
        return function(*args)
    except Exception:
        # Invalid-input workloads include the same exception-catching overhead
        # on both sides. Exact outcomes are checked outside the timed region.
        return None


def outcome(function, args):
    try:
        return {"value": encode(function(*args))}
    except Exception as error:
        return {"exception": f"{type(error).__module__}.{type(error).__qualname__}", "message": str(error)}


def protocol_outcomes(module, m):
    """Adversarial boundary probes kept outside timings and model write access."""
    if module == "netaddr.ip":
        probes = {
            "empty": [],
            "duplicates": ["192.0.2.1", "192.0.2.1"],
            "adjacent": ["192.0.2.0/31", "192.0.2.2/31"],
            "mixed_versions": ["192.0.2.1", "2001:db8::1"],
            "generator": (value for value in ["192.0.2.1", "192.0.2.2"]),
            "non_iterable": 5,
            "invalid_member": ["192.0.2.1", "not-an-address"],
        }
        return {name: outcome(m.cidr_merge, [value]) for name, value in probes.items()}
    import builtins
    import struct
    outcomes = {}
    trace = []

    class Number(int):
        def __rshift__(self, other):
            trace.append(["rshift", other])
            return super().__rshift__(other)
        def __and__(self, other):
            trace.append(["and", other])
            return super().__and__(other)

    class Bytes(bytes):
        pass

    for value in (True, False, -1, 1 << 48, 1 << 160, 1.5, Number(VALUE)):
        trace.clear()
        key = f"int_to_packed/{type(value).__name__}/{value}"
        outcomes[key] = {"outcome": outcome(m.int_to_packed, [value]), "trace": list(trace)}
    for value in (bytes.fromhex("001122aabbcc"), bytearray.fromhex("001122aabbcc"),
                  memoryview(bytes.fromhex("001122aabbcc")), Bytes.fromhex("001122aabbcc"), b"short", "text"):
        outcomes["packed_to_int/" + type(value).__name__ + "/" + str(len(value))] = outcome(m.packed_to_int, [value])
    for name in ("int_to_words", "int_to_str", "int_to_bits", "int_to_bin"):
        for value in (True, -1, 1 << 48, 1 << 160, 1.5):
            outcomes[f"{name}/{value}"] = outcome(getattr(m, name), [value])

    old = m.int_to_words
    try:
        m.int_to_words = lambda value, dialect: [1, 2, 3, 4, 5, 6]
        outcomes["int_to_words/rebound-global"] = outcome(m.int_to_str, [VALUE])
    finally:
        m.int_to_words = old

    class Format:
        def __mod__(self, word):
            trace.append(["format", word])
            return f"<{word}>"
    class Separator:
        def join(self, words):
            trace.append(["join", list(words)])
            return "~".join(words)
    class Dialect(m.mac_unix):
        word_fmt, word_sep = Format(), Separator()
    trace.clear()
    outcomes["int_to_str/custom-protocols"] = {"outcome": outcome(m.int_to_str, [VALUE, Dialect]), "trace": list(trace)}

    class Pattern:
        def __init__(self, kind):
            self.kind = kind
        def findall(self, addr):
            trace.append([self.kind, str(addr)])
            if self.kind == "typeerror":
                raise TypeError("pattern rejected value")
            return [("ab", "cd", "ef", "01", "02", "03")]
    old = m.RE_MAC_FORMATS
    try:
        m.RE_MAC_FORMATS = [Pattern("typeerror"), Pattern("match")]
        trace.clear()
        outcomes["valid_str/rebound-patterns"] = {"outcome": outcome(m.valid_str, ["custom"]), "trace": list(trace)}
        trace.clear()
        outcomes["str_to_int/typeerror-order"] = {"outcome": outcome(m.str_to_int, ["custom"]), "trace": list(trace)}
        m.RE_MAC_FORMATS = [Pattern("match")]
        outcomes["str_to_int/custom-pattern"] = outcome(m.str_to_int, ["custom"])
    finally:
        m.RE_MAC_FORMATS = old

    old_int = builtins.int
    def wrapped_int(*args, **kwargs):
        trace.append([str(arg) for arg in args])
        return old_int(*args, **kwargs)
    trace.clear()
    try:
        builtins.int = wrapped_int
        value = m.str_to_int("00:11:22:aa:bb:cc")
    finally:
        builtins.int = old_int
    result = {"value": encode(value)}
    outcomes["str_to_int/rebound-builtin"] = {"outcome": result, "trace": list(trace)}

    pack, unpack = struct.pack, struct.unpack
    def wrapped_pack(fmt, *values):
        trace.append(["pack", fmt])
        return pack(fmt, *values)
    def wrapped_unpack(fmt, data):
        trace.append(["unpack", fmt])
        return unpack(fmt, data)
    trace.clear()
    try:
        struct.pack, struct.unpack = wrapped_pack, wrapped_unpack
        results = [outcome(m.int_to_packed, [VALUE]), outcome(m.packed_to_int, [bytes.fromhex("001122aabbcc")])]
    finally:
        struct.pack, struct.unpack = pack, unpack
    outcomes["packed/stdlib-protocols"] = {"outcomes": results, "trace": list(trace)}
    return outcomes


def measure(module, package_root, target, symbol, mode, loops, sample_seconds, seed):
    package_root = package_root.resolve()
    sys.path.insert(0, str(package_root))
    m = importlib.import_module(module)
    package = importlib.import_module("netaddr")
    if not Path(package.__file__).resolve().is_relative_to(package_root):
        raise ValueError("benchmark imported the wrong package")
    if target == "upstream":
        if "netaddr._netaddr_rs" in sys.modules:
            raise ValueError("upstream benchmark loaded native code")
    else:
        native = getattr(importlib.import_module("netaddr._netaddr_rs"), symbol)
        if not all(getattr(m, c["function"]) is getattr(native, c["function"]) for c in suite(module)):
            raise ValueError("benchmark functions do not have native provenance")
    if mode == "semantics":
        return {"outcomes": protocol_outcomes(module, m)}
    workloads = list(suite(module))
    random.Random(seed).shuffle(workloads)
    data, profiler = {}, cProfile.Profile()
    for workload in workloads:
        name = workload["name"]
        function, args = getattr(m, workload["function"]), decode(workload["args"], m)
        expected = outcome(function, args)
        stmt = lambda: invoke(function, args)
        timer = timeit.Timer(stmt)
        for _ in range(64):
            stmt()
        if mode == "calibrate":
            count = 64
            while count <= 10_000_000:
                elapsed = timer.timeit(count)
                if elapsed >= sample_seconds:
                    break
                count *= max(2, min(16, int(sample_seconds / max(elapsed, 1e-9))))
            data[name] = {"loops": min(count, 10_000_000), "outcome": expected}
        elif mode == "profile":
            profiler.enable()
            for _ in range(min(loops[name], 2000)):
                stmt()
            profiler.disable()
        else:
            count = loops[name]
            data[name] = {"ns": timer.timeit(count) * 1e9 / count, "outcome": expected}
    profiles = []
    if mode == "profile":
        for (file, line, name), (primitive, calls, own, cumulative, _) in sorted(
                pstats.Stats(profiler).stats.items(), key=lambda row: row[1][3], reverse=True):
            if Path(file).name == "performance_worker.py":
                continue
            profiles.append({"function": f"{Path(file).name}:{line}:{name}", "calls": calls,
                             "self_seconds": own, "cumulative_seconds": cumulative})
            if len(profiles) >= 20:
                break
    return {"data": data, "profile": profiles, "package": str(Path(package.__file__).resolve()),
            "python": sys.version, "gc_timed": False}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--package-root", type=Path, required=True)
    parser.add_argument("--module", required=True)
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--target", choices=("upstream", "native"), required=True)
    parser.add_argument("--mode", choices=("calibrate", "sample", "profile", "semantics"), required=True)
    parser.add_argument("--loops", default="{}")
    parser.add_argument("--sample-seconds", type=float, default=.015)
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args()
    print(json.dumps(measure(args.module, args.package_root, args.target, args.symbol, args.mode,
                             json.loads(args.loops), args.sample_seconds, args.seed)))


if __name__ == "__main__":
    main()
