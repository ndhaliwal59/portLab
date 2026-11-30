"""Bounded, declarative setup and public operations for stateful workloads.

These programs are frozen data, never Python source or shell commands. They run
only in the normal installed-wheel workload sandbox.
"""
from __future__ import annotations

import ast
import hashlib
import importlib
import io
import json
import operator
import re
import zipfile
from xml.etree import ElementTree

_IMPORT = re.compile(r"^[A-Za-z]\w*(?:\.[A-Za-z]\w*)*$")


def _sha256_bytes(data):
    """Observe large byte buffers without serializing their entire contents."""
    view = memoryview(data)
    if view.nbytes > 16 * 1024 * 1024:
        raise ValueError("SHA-256 observation is limited to 16 MiB")
    return hashlib.sha256(view).hexdigest()


_BUILTINS = {"len": len, "list": list, "tuple": tuple, "dict": dict,
             "sorted": sorted, "bool": bool, "str": str, "sha256_bytes": _sha256_bytes}
_TYPES = {"int": int, "str": str, "float": float, "bool": bool,
          "bytes": bytes, "object": object}
CALLBACKS = {name: getattr(operator, name) for name in (
    "add", "and_", "contains", "eq", "floordiv", "ge", "getitem", "gt",
    "itemgetter", "le", "lshift", "lt", "mod", "mul", "ne", "neg", "not_",
    "or_", "pos", "pow", "rshift", "sub", "truediv", "xor")}
def _zip_fixture(text):
    files = json.loads(text)
    if (not isinstance(files, dict) or len(files) > 128
            or any(not isinstance(name, str) or not isinstance(value, str) for name, value in files.items())):
        raise ValueError("ZIP fixture must map at most 128 member names to text")
    archive = zipfile.ZipFile(io.BytesIO(), "w")
    for name, value in files.items():
        archive.writestr(name, value)
    return archive


LITERAL_FIXTURES = {"ast.parse": ast.parse, "zipfile.ZipFile": _zip_fixture,
                    "xml.etree.ElementTree.fromstring": ElementTree.fromstring}
LITERAL_FIXTURE_MAX_CHARS = 65_536
MAX_STEPS = 128
MAX_NODES = 2048


def validate_operations(program, package):
    """Reject unknown operations, private access, forward refs and unbounded data."""
    if (not isinstance(program, dict) or set(program) != {"kind", "setup", "run"}
            or program["kind"] != "operations"):
        raise ValueError("operation scenario must contain kind, setup and run")
    if any(not isinstance(program[key], list) for key in ("setup", "run")):
        raise ValueError("operation scenario setup and run must be lists")
    if not program["run"] or len(program["setup"]) + len(program["run"]) > MAX_STEPS:
        raise ValueError("operation scenario has an invalid step count")
    names, nodes = set(), [0]

    def public(name):
        return isinstance(name, str) and name.isidentifier() and not name.startswith("_")

    def expression(value, depth=0):
        nodes[0] += 1
        if depth > 24 or nodes[0] > MAX_NODES or not isinstance(value, dict):
            raise ValueError("operation scenario expression is too complex")
        keys = set(value)
        if keys == {"literal"}:
            # JSON decoding and tagged input validation are shared with calls.
            return
        if keys == {"ref"} and isinstance(value["ref"], str) and value["ref"] in names:
            return
        if (keys == {"fixture", "text"} and isinstance(value["fixture"], str)
                and value["fixture"] in LITERAL_FIXTURES and type(value["text"]) is str
                and len(value["text"]) <= LITERAL_FIXTURE_MAX_CHARS):
            return
        if (keys == {"callback"} and isinstance(value["callback"], dict)
                and set(value["callback"]) == {"module", "name"}
                and value["callback"]["module"] == "operator"
                and isinstance(value["callback"]["name"], str)
                and value["callback"]["name"] in CALLBACKS):
            return
        if keys == {"api"}:
            api = value["api"]
            if (isinstance(api, dict) and set(api) == {"module", "name"}
                    and isinstance(api["module"], str) and _IMPORT.fullmatch(api["module"])
                    and (api["module"] == package or api["module"].startswith(package + "."))
                    and public(api["name"])):
                return
        elif keys == {"attribute", "name"} and public(value["name"]):
            expression(value["attribute"], depth + 1)
            return
        elif keys == {"index", "key"}:
            expression(value["index"], depth + 1)
            expression(value["key"], depth + 1)
            return
        elif keys == {"generic", "types"}:
            expression(value["generic"], depth + 1)
            if (not isinstance(value["types"], list) or not value["types"] or
                    any(not isinstance(name, str) or name not in _TYPES for name in value["types"])):
                raise ValueError("unsupported generic type arguments")
            return
        elif keys in ({"call", "args", "kwargs"}, {"builtin", "args"}):
            if "call" in value:
                expression(value["call"], depth + 1)
                kwargs = value["kwargs"]
                if not isinstance(kwargs, dict) or any(not public(key) for key in kwargs):
                    raise ValueError("invalid operation scenario keyword")
                for child in kwargs.values():
                    expression(child, depth + 1)
            elif not isinstance(value["builtin"], str) or value["builtin"] not in _BUILTINS:
                raise ValueError("unsupported operation scenario builtin")
            if not isinstance(value["args"], list):
                raise ValueError("operation scenario args must be a list")
            for child in value["args"]:
                expression(child, depth + 1)
            return
        elif (keys == {"compare", "left", "right"} and isinstance(value["compare"], str)
              and value["compare"] in {"in", "not_in"}):
            expression(value["left"], depth + 1)
            expression(value["right"], depth + 1)
            return
        raise ValueError("unsupported operation scenario expression or unresolved reference")

    captures = 0
    for phase in ("setup", "run"):
        for step in program[phase]:
            if not isinstance(step, dict):
                raise ValueError("operation scenario step must be an object")
            keys = set(step)
            if keys == {"assign", "value"} and public(step["assign"]):
                expression(step["value"])
                names.add(step["assign"])
            elif phase == "run" and keys == {"setitem", "key", "value"}:
                for name in ("setitem", "key", "value"):
                    expression(step[name])
            elif phase == "run" and keys == {"delitem", "key"}:
                expression(step["delitem"])
                expression(step["key"])
            elif phase == "run" and keys in ({"capture"}, {"evaluate"}):
                expression(next(iter(step.values())))
                captures += "capture" in step
            else:
                raise ValueError("unsupported operation scenario step")
    if not captures:
        raise ValueError("operation scenario needs an observable result")
    return program


def compile_operations(program, package, decode):
    """Resolve a checked program to closures; prepare fresh objects per invocation."""
    validate_operations(program, package)

    def expression(value):
        if "literal" in value:
            return lambda state: decode(value["literal"])
        if "ref" in value:
            return lambda state: state[value["ref"]]
        if "fixture" in value:
            parse = LITERAL_FIXTURES[value["fixture"]]
            return lambda state: parse(value["text"])
        if "callback" in value:
            callback = CALLBACKS[value["callback"]["name"]]
            return lambda state: callback
        if "api" in value:
            api = value["api"]
            resolved = getattr(importlib.import_module(api["module"]), api["name"])
            return lambda state: resolved
        if "attribute" in value:
            base, name = expression(value["attribute"]), value["name"]
            return lambda state: getattr(base(state), name)
        if "index" in value:
            base, key = expression(value["index"]), expression(value["key"])
            return lambda state: base(state)[key(state)]
        if "generic" in value:
            base = expression(value["generic"])
            types = tuple(_TYPES[name] for name in value["types"])
            key = types[0] if len(types) == 1 else types
            return lambda state: base(state)[key]
        if "compare" in value:
            left, right = expression(value["left"]), expression(value["right"])
            if value["compare"] == "in":
                return lambda state: left(state) in right(state)
            return lambda state: left(state) not in right(state)
        args = [expression(arg) for arg in value["args"]]
        if "builtin" in value:
            call = _BUILTINS[value["builtin"]]
            return lambda state: call(*(arg(state) for arg in args))
        function = expression(value["call"])
        kwargs = {key: expression(arg) for key, arg in value["kwargs"].items()}
        return lambda state: function(state)(*(arg(state) for arg in args),
                                             **{key: arg(state) for key, arg in kwargs.items()})

    def statements(steps):
        compiled = []
        for step in steps:
            if "assign" in step:
                name, expr = step["assign"], expression(step["value"])
                compiled.append((False, lambda state, name=name, expr=expr:
                                 state.__setitem__(name, expr(state))))
            elif "setitem" in step or "delitem" in step:
                kind = "setitem" if "setitem" in step else "delitem"
                base, key = expression(step[kind]), expression(step["key"])
                if kind == "setitem":
                    expr = expression(step["value"])
                    compiled.append((False, lambda state, base=base, key=key, expr=expr:
                                     operator.setitem(base(state), key(state), expr(state))))
                else:
                    compiled.append((False, lambda state, base=base, key=key:
                                     operator.delitem(base(state), key(state))))
            else:
                capture = "capture" in step
                compiled.append((capture, expression(step["capture" if capture else "evaluate"])))
        return compiled

    setup_steps, run_steps = statements(program["setup"]), statements(program["run"])

    def setup(*args, **kwargs):
        if args or kwargs:
            raise ValueError("operation scenario inputs are frozen in its steps")
        state = {}
        for _, execute in setup_steps:
            execute(state)
        return state

    def run(state):
        results = []
        for capture, execute in run_steps:
            value = execute(state)
            if capture:
                results.append(value)
        return results

    return setup, run, lambda result, state: result
