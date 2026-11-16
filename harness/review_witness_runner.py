"""Controller-owned, offline execution of bounded independent review probes."""
from __future__ import annotations

import ast
import builtins
import json
import sys
import traceback
from pathlib import Path


_ALLOWED_NODES = (ast.Module, ast.FunctionDef, ast.arguments, ast.arg, ast.Return,
    ast.Expr, ast.Assign, ast.AnnAssign, ast.Name, ast.Load, ast.Store, ast.Constant,
    ast.Call, ast.Attribute, ast.keyword, ast.If, ast.Compare, ast.Eq, ast.NotEq,
    ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.BoolOp, ast.And, ast.Or, ast.UnaryOp,
    ast.Not, ast.List, ast.Tuple, ast.Dict, ast.Subscript, ast.Slice, ast.BinOp,
    ast.Add, ast.Mult, ast.For, ast.comprehension, ast.ListComp, ast.Set, ast.SetComp,
    ast.JoinedStr, ast.FormattedValue)
_SAFE_BUILTINS = {name: getattr(builtins, name) for name in
    ("bytes", "bytearray", "str", "int", "bool", "list", "tuple", "dict",
     "len", "range", "enumerate", "Exception", "ValueError", "TypeError")}


def _validate(source):
    if not isinstance(source, str) or len(source.encode("utf-8")) > 4096:
        raise ValueError("witness source must be at most 4 KiB")
    tree = ast.parse(source, mode="exec")
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef) or tree.body[0].name != "probe":
        raise ValueError("witness must define exactly one synchronous probe(package) function")
    function = tree.body[0]
    if len(function.args.args) != 1 or function.args.args[0].arg != "package" or function.args.vararg or function.args.kwarg:
        raise ValueError("probe signature must be probe(package)")
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_NODES):
            raise ValueError(f"witness syntax is not allowed: {type(node).__name__}")
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise ValueError("private and dunder attribute access is not allowed")
        if isinstance(node, ast.Name) and node.id.startswith("_"):
            raise ValueError("private names are not allowed")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id not in _SAFE_BUILTINS:
            if node.func.id != "probe":
                raise ValueError("witness calls must use the package API or bounded safe builtins")
    return compile(tree, "<review-witness>", "exec")


def _safe_value(value, depth=0):
    if depth > 8:
        raise ValueError("witness result nesting exceeds the limit")
    if value is None or type(value) in (str, int, float, bool):
        return value
    if isinstance(value, (bytes, bytearray)):
        return {"bytes_hex": bytes(value).hex()[:16384]}
    if isinstance(value, (list, tuple)):
        if len(value) > 1024:
            raise ValueError("witness result has too many items")
        return [_safe_value(item, depth + 1) for item in value]
    if isinstance(value, dict):
        if len(value) > 1024 or any(not isinstance(key, (str, int, float, bool)) for key in value):
            raise ValueError("witness result has unsupported mapping keys or too many items")
        return {str(key): _safe_value(item, depth + 1) for key, item in value.items()}
    raise ValueError(f"witness returned unsupported type {type(value).__module__}.{type(value).__qualname__}")


def main(config_path):
    config = json.loads(Path(config_path).read_text())
    source = config["source"]
    package_name = config["package"]
    site = config["site"]
    try:
        code = _validate(source)
        sys.path.insert(0, site)
        package = __import__(package_name, fromlist=["*"])
        namespace = {"__builtins__": _SAFE_BUILTINS}
        exec(code, namespace, namespace)
        result = _safe_value(namespace["probe"](package))
        outcome = {"status": "return", "value": result}
    except BaseException as error:
        outcome = {"status": "exception", "exception":
            f"{type(error).__module__}.{type(error).__qualname__}",
            "message": str(error)[:1000]}
    encoded = json.dumps(outcome, sort_keys=True, separators=(",", ":"))
    print(encoded[:24000])


if __name__ == "__main__":
    main(sys.argv[1])
