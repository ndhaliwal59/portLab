"""Isolated JSON-lines evaluator. Deliberately imports no harness modules."""
import argparse
import base64
import importlib
import json
from pathlib import Path
import sys


def decode(value, module):
    if isinstance(value, list):
        return [decode(v, module) for v in value]
    if isinstance(value, dict):
        if "$tuple" in value:
            return tuple(decode(v, module) for v in value["$tuple"])
        if "$bytes" in value:
            return base64.b64decode(value["$bytes"])
        if "$dialect" in value:
            base = getattr(module, value["$dialect"])
            return type("CharacterizedDialect", (base,), value["attrs"]) if "attrs" in value else base
        if "$index" in value:
            class Index:
                def __index__(self):
                    return value["$index"]
                def __repr__(self):
                    return f"Index({value['$index']})"
            return Index()
        return {k: decode(v, module) for k, v in value.items()}
    return value


def encode(value):
    kind = f"{type(value).__module__}.{type(value).__qualname__}"
    if value is None or isinstance(value, (str, bool)):
        data = value
    elif isinstance(value, (int, float)):
        data = repr(value)
    elif isinstance(value, bytes):
        data = base64.b64encode(value).decode()
    elif isinstance(value, (list, tuple)):
        data = [encode(v) for v in value]
    elif isinstance(value, dict):
        data = [[encode(k), encode(v)] for k, v in value.items()]
    elif kind.startswith("netaddr."):
        data = str(value)
    else:
        raise TypeError(f"unsupported oracle result type: {kind}")
    return {"type": kind, "value": data}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--package-root", type=Path, required=True)
    args = parser.parse_args()
    package_root = args.package_root.resolve()
    sys.path.insert(0, str(package_root))
    for line in sys.stdin:
        try:
            request = json.loads(line)
            module = importlib.import_module(request["module"])
            package = importlib.import_module("netaddr")
            assert Path(package.__file__).resolve().is_relative_to(package_root)
            function = getattr(module, request["function"])
            provenance = {"package": str(Path(package.__file__).resolve()),
                          "function_module": getattr(function, "__module__", None),
                          "native_loaded": "netaddr._netaddr_rs" in sys.modules}
            try:
                result = function(*decode(request.get("args", []), module), **decode(request.get("kwargs", {}), module))
                outcome = {"value": encode(result)}
            except Exception as error:
                outcome = {"exception": f"{type(error).__module__}.{type(error).__qualname__}", "message": str(error)}
            response = {"outcome": outcome, "provenance": provenance}
        except Exception as error:
            response = {"protocol_error": f"{type(error).__name__}: {error}"}
        print(json.dumps(response, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    main()
