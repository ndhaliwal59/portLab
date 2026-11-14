"""Deterministic public-API workloads from literal calls in the pinned tests."""
from __future__ import annotations

import ast
import json
import math
import math
import re
from pathlib import Path


_IMPORT = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$")
_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}$")
PRIMARY_LIMIT = 3
REGRESSION_LIMIT = 1
_MAX_UNIQUE = 500
_MAX_PARAM_CASES = 12


class _Missing:
    pass


_MISSING = _Missing()


class WorkloadSourceError(ValueError):
    """The pinned tests do not contain a public call that can be frozen."""

    def __init__(self):
        self.blocker = {"stage": "discovery", "code": "workloads-missing",
                        "reason": "pinned tests contain no literal public-API calls",
                        "remedy": "pass a workload manifest before acceleration"}
        super().__init__(self.blocker["reason"])


def derive_workloads(spec):
    """Freeze representative literal test calls as the public-API manifest.

    The result is validated workload JSON. It does not invent arguments, and it
    does not call the library.
    """
    from .project_analysis import validate_workloads

    package = getattr(spec, "package", None)
    if not isinstance(package, str) or not package.isidentifier():
        raise WorkloadSourceError()
    reference = Path(spec.root) / spec.reference
    found = []
    for relative in getattr(spec, "tests", None) or []:
        path = reference / relative
        if not path.is_file() or path.is_symlink():
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeError):
            continue
        found.extend(_module_calls(tree, package))
    unique = []
    seen = set()
    for item in found:
        try:
            weight = float(item.get("weight", 1.0))
        except (TypeError, ValueError):
            weight = 0.0
        if not math.isfinite(weight) or weight <= 0:
            unavailable.append({"source": item.get("source", "unknown"),
                                "kind": item.get("source_kind", "unknown"),
                                "reason": "invalid-importance-weight"})
            continue
        item["weight"] = weight
        key = (item["module"], item["function"],
               json.dumps(item["args"], sort_keys=True, separators=(",", ":")),
               json.dumps(item["kwargs"], sort_keys=True, separators=(",", ":")))
        if key in seen:
            continue
        seen.add(key)
        unique.append({**item, "key": key, "size": len(key[2]) + len(key[3])})
        if len(unique) >= _MAX_UNIQUE:
            break
    if not unique:
        raise WorkloadSourceError()
    unique.sort(key=lambda item: (-item["size"], item["module"], item["function"], item["key"][2], item["key"][3]))
    largest = {}
    for item in unique:
        largest.setdefault((item["module"], item["function"]), item)
    primaries = sorted(largest.values(), key=lambda item: (
        -item["size"], item["module"], item["function"], item["key"][2], item["key"][3]))[:PRIMARY_LIMIT]
    primary_keys = {item["key"] for item in primaries}
    regressions = [item for item in reversed(unique) if item["key"] not in primary_keys][:REGRESSION_LIMIT]
    workloads = []
    counts = {}
    for item, role, case in (
            *[(item, "primary", "valid") for item in primaries],
            *[(item, "regression", "boundary") for item in regressions]):
        key = (item["function"], role)
        counts[key] = counts.get(key, 0) + 1
        workloads.append(_workload(item, role, counts[key], case))
    return validate_workloads({"schema_version": 1, "workloads": workloads})


def derive_discovery_workloads(spec):
    """Build discovery-only cases from safe, literal source evidence.

    This intentionally returns its own manifest and provenance table. The
    acceptance workload file is never read or rewritten here. Unsupported files
    are recorded as unavailable evidence rather than imported or executed.
    """
    from .project_analysis import validate_workloads

    package = getattr(spec, "package", None)
    if not isinstance(package, str) or not package.isidentifier():
        raise WorkloadSourceError()
    reference = Path(spec.root) / spec.reference
    sources = []
    for relative in sorted(getattr(spec, "tests", None) or []):
        sources.append((relative, "selected-test", 1.0))
    for dirname, kind in (("benchmarks", "benchmark"), ("benchmark", "benchmark"),
                          ("asv_benchmarks", "benchmark"), ("examples", "usage"),
                          ("usage", "usage")):
        root = reference / dirname
        if root.is_dir() and not root.is_symlink():
            for path in sorted(root.rglob("*.py")):
                if path.is_symlink() or any(part.startswith(".") for part in path.relative_to(reference).parts):
                    continue
                sources.append((path.relative_to(reference).as_posix(), kind, 1.0))
    found, unavailable = [], []
    # A workload scenario is declarative setup/run/observe data, not a shell
    # command. Reuse only explicitly declared scenario cases and preserve their
    # weight/provenance separately from the frozen acceptance manifest.
    configured = getattr(spec, "workload", None)
    if isinstance(configured, str):
        try:
            declared = json.loads((Path(spec.root) / configured).read_text(encoding="utf-8"))
            for item in declared.get("workloads", []):
                if isinstance(item, dict) and isinstance(item.get("scenario"), dict):
                    found.append({"module": item["module"], "function": item["function"],
                        "args": item.get("args", []), "kwargs": item.get("kwargs", {}),
                        "scenario": item["scenario"],
                        "source": configured, "source_kind": "declared-scenario",
                        "weight": item.get("importance_weight", 1.0)})
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError, KeyError):
            unavailable.append({"source": configured, "kind": "declared-scenario",
                                "reason": "unsupported-manifest"})
    seen_paths = set()
    for relative, kind, default_weight in sources:
        if relative in seen_paths:
            continue
        seen_paths.add(relative)
        path = reference / relative
        try:
            if not path.is_file() or path.is_symlink():
                unavailable.append({"source": relative, "kind": kind, "reason": "missing-or-unsafe"})
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeError) as error:
            unavailable.append({"source": relative, "kind": kind,
                                "reason": type(error).__name__})
            continue
        for item in _module_calls(tree, package):
            found.append({**item, "source": relative, "source_kind": kind,
                          "weight": default_weight})
    unique = {}
    for item in found:
        key = (item["module"], item["function"],
               json.dumps(item["args"], sort_keys=True, separators=(",", ":")),
               json.dumps(item["kwargs"], sort_keys=True, separators=(",", ":")),
               item.get("source", "unknown"))
        prior = unique.get(key)
        if prior is None or (item["source_kind"], item["source"]) < (prior["source_kind"], prior["source"]):
            unique[key] = {**item, "key": key}
    # The cap bounds evidence size only; unlike the old selector it does not
    # cap the number of files or selected implementation tasks.
    ordered = sorted(unique.values(), key=lambda row: (row["module"], row["function"], row["key"][2],
                                                        row["key"][3], row["source"]))[:_MAX_UNIQUE]
    if not ordered:
        raise WorkloadSourceError()
    workloads, provenance = [], []
    counts = {}
    for item in ordered:
        counts[item["function"]] = counts.get(item["function"], 0) + 1
        identifier = re.sub(r"[^A-Za-z0-9_.-]", "-", f"discovery-{item['function']}-{counts[item['function']]}")[:80]
        workload = _workload(item, "primary", counts[item["function"]], "valid")
        if "scenario" in item:
            workload["scenario"] = item["scenario"]
        workload["id"] = identifier if _ID.fullmatch(identifier) else f"discovery-{len(workloads) + 1}"
        workloads.append(workload)
        provenance.append({"id": workload["id"], "source": item["source"],
                           "source_kind": item["source_kind"], "importance_weight": item["weight"]})
    manifest = validate_workloads({"schema_version": 1, "workloads": workloads})
    return {"manifest": manifest, "provenance": provenance,
            "unavailable_sources": sorted(unavailable, key=lambda row: (row["source"], row["reason"]))}


def _workload(item, role, index, case):
    identifier = f"{item['function']}-{role}-{index}"
    identifier = re.sub(r"[^A-Za-z0-9_.-]", "-", identifier)[:80]
    if not _ID.fullmatch(identifier):
        identifier = f"call-{role}-{index}"
    return {"id": identifier, "module": item["module"], "function": item["function"],
            "role": role, "args": item["args"], "kwargs": item["kwargs"],
            "native_observation_module": item["module"], "native_calls_per_call": 1,
            "native_required": True, "projection": [], "case": case}


def _module_calls(tree, package):
    bound = {}
    env = {}
    found = []
    _scan_stmts(tree.body, bound, env, package, found, raises=False)
    return found


def _scan_function(fn, bound, env, package, found):
    local_bound = dict(bound)
    _collect_imports(fn.body, package, local_bound)
    for case in _parametrize_cases(fn, env):
        local = dict(env)
        local.update(case)
        _scan_stmts(fn.body, local_bound, local, package, found, raises=False)


def _scan_class(node, bound, env, package, found):
    local_bound = dict(bound)
    _collect_imports(node.body, package, local_bound)
    for stmt in node.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _scan_function(stmt, local_bound, env, package, found)
        elif isinstance(stmt, ast.ClassDef):
            _scan_class(stmt, local_bound, env, package, found)


def _scan_stmts(stmts, bound, env, package, found, raises):
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _scan_function(stmt, bound, env, package, found)
        elif isinstance(stmt, ast.ClassDef):
            _scan_class(stmt, bound, env, package, found)
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            _bind_import(stmt, package, bound)
        elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            _record_tree(stmt.value, bound, env, package, found, raises)
            value = _eval(stmt.value, env)
            if value is _MISSING:
                env.pop(stmt.targets[0].id, None)
            else:
                env[stmt.targets[0].id] = value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            _record_tree(stmt.value, bound, env, package, found, raises)
            value = _eval(stmt.value, env)
            if value is _MISSING:
                env.pop(stmt.target.id, None)
            else:
                env[stmt.target.id] = value
        elif isinstance(stmt, ast.If):
            _record_tree(stmt.test, bound, env, package, found, raises)
            _scan_stmts(stmt.body, bound, dict(env), package, found, raises)
            _scan_stmts(stmt.orelse, bound, dict(env), package, found, raises)
        elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            _record_tree(stmt.iter if isinstance(stmt, (ast.For, ast.AsyncFor)) else stmt.test,
                         bound, env, package, found, raises)
            _scan_stmts(stmt.body, bound, dict(env), package, found, raises)
            _scan_stmts(stmt.orelse, bound, dict(env), package, found, raises)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            inner = raises or any(_is_raises(item.context_expr) for item in stmt.items)
            for item in stmt.items:
                _record_tree(item.context_expr, bound, env, package, found, raises)
            _scan_stmts(stmt.body, bound, env, package, found, inner)
        elif isinstance(stmt, ast.Try):
            _scan_stmts(stmt.body, bound, dict(env), package, found, raises)
            for handler in stmt.handlers:
                _scan_stmts(handler.body, bound, dict(env), package, found, raises)
            _scan_stmts(stmt.orelse, bound, dict(env), package, found, raises)
            _scan_stmts(stmt.finalbody, bound, dict(env), package, found, raises)
        else:
            _record_tree(stmt, bound, env, package, found, raises)


def _collect_imports(stmts, package, bound):
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            _bind_import(stmt, package, bound)
        elif isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While)):
            _collect_imports(stmt.body, package, bound)
            _collect_imports(stmt.orelse, package, bound)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            _collect_imports(stmt.body, package, bound)
        elif isinstance(stmt, ast.Try):
            _collect_imports(stmt.body, package, bound)
            for handler in stmt.handlers:
                _collect_imports(handler.body, package, bound)
            _collect_imports(stmt.orelse, package, bound)
            _collect_imports(stmt.finalbody, package, bound)


def _bind_import(node, package, bound):
    if isinstance(node, ast.Import):
        for alias in node.names:
            module = alias.name if alias.asname else alias.name.split(".")[0]
            local = alias.asname or alias.name.split(".")[0]
            if alias.asname:
                module = alias.name
            if module == package or module.startswith(package + "."):
                bound[local] = ("module", module)
        return
    if not isinstance(node, ast.ImportFrom) or node.level or not node.module:
        return
    if not (node.module == package or node.module.startswith(package + ".")):
        return
    for alias in node.names:
        if alias.name == "*" or alias.name.startswith("_"):
            continue
        bound[alias.asname or alias.name] = ("call", node.module, alias.name)


def _parametrize_cases(fn, env):
    cases = [{}]
    for deco in fn.decorator_list:
        if not isinstance(deco, ast.Call) or not _decorator_name(deco.func).endswith("parametrize"):
            continue
        if len(deco.args) < 2:
            continue
        names = _eval(deco.args[0], env)
        values = _eval(deco.args[1], env)
        if isinstance(names, str):
            names = [part.strip() for part in names.split(",") if part.strip()]
        if not isinstance(names, list) or not names or any(type(name) is not str or not name.isidentifier() for name in names):
            continue
        if not isinstance(values, list) or not values:
            continue
        rows = []
        for item in values:
            if len(names) == 1:
                rows.append({names[0]: item})
            elif isinstance(item, list) and len(item) == len(names):
                rows.append(dict(zip(names, item)))
            else:
                rows = []
                break
        if not rows:
            continue
        product = []
        for base in cases:
            for row in rows:
                product.append({**base, **row})
                if len(product) >= _MAX_PARAM_CASES:
                    break
            if len(product) >= _MAX_PARAM_CASES:
                break
        cases = product or cases
    return cases


def _decorator_name(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    parts.reverse()
    return ".".join(parts)


def _is_raises(node):
    if not isinstance(node, ast.Call):
        return False
    parts = _attribute_chain(node.func)
    return bool(parts) and parts[-1] == "raises"


def _record_tree(node, bound, env, package, found, raises):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return
    if isinstance(node, ast.Call):
        _consider(node, bound, env, package, found, raises)
    for child in ast.iter_child_nodes(node):
        _record_tree(child, bound, env, package, found, raises)


def _consider(node, bound, env, package, found, raises):
    if raises:
        return
    resolved = _resolve(node, bound, package)
    if resolved is None:
        return
    arguments = _arguments(node, env)
    if arguments is None:
        return
    args, kwargs = arguments
    module, function = resolved
    found.append({"module": module, "function": function, "args": args, "kwargs": kwargs})


def _resolve(node, bound, package):
    parts = _attribute_chain(node.func)
    if not parts:
        return None
    info = bound.get(parts[0])
    if not info:
        return None
    if info[0] == "call":
        if len(parts) != 1:
            return None
        module, function = info[1], info[2]
    else:
        if len(parts) < 2:
            return None
        function = parts[-1]
        module = info[1] if len(parts) == 2 else info[1] + "." + ".".join(parts[1:-1])
    if (not function.isidentifier() or function.startswith("_") or
            not _IMPORT.fullmatch(module) or
            not (module == package or module.startswith(package + "."))):
        return None
    return module, function


def _attribute_chain(node):
    parts = []
    while isinstance(node, ast.Attribute):
        if not node.attr.isidentifier():
            return None
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    parts.reverse()
    return parts


def _arguments(node, env):
    if any(keyword.arg is None for keyword in node.keywords):
        return None
    args = []
    for arg in node.args:
        value = _eval(arg, env)
        if value is _MISSING:
            return None
        args.append(value)
    kwargs = {}
    for keyword in node.keywords:
        if not keyword.arg.isidentifier():
            return None
        value = _eval(keyword.value, env)
        if value is _MISSING:
            return None
        kwargs[keyword.arg] = value
    return args, kwargs


def _eval(node, env):
    if isinstance(node, ast.Constant):
        value = node.value
        if type(value) in (str, int, bool) or value is None:
            return value
        if type(value) is float and math.isfinite(value):
            return value
        return _MISSING
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        value = _eval(node.operand, env)
        if type(value) in (int, float) and type(value) is not bool:
            return -value
        return _MISSING
    if isinstance(node, ast.Name):
        return env.get(node.id, _MISSING)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _eval(node.left, env), _eval(node.right, env)
        if type(left) is str and type(right) is str:
            return left + right
        if type(left) is int and type(right) is int:
            return left + right
        return _MISSING
    if isinstance(node, (ast.List, ast.Tuple)):
        values = [_eval(item, env) for item in node.elts]
        if any(item is _MISSING for item in values):
            return _MISSING
        return values
    if isinstance(node, ast.Dict):
        result = {}
        for key_node, value_node in zip(node.keys, node.values):
            if key_node is None:
                return _MISSING
            key = _eval(key_node, env)
            value = _eval(value_node, env)
            if type(key) is not str or value is _MISSING:
                return _MISSING
            result[key] = value
        return result
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            if isinstance(value, ast.Constant) and type(value.value) is str:
                parts.append(value.value)
            else:
                return _MISSING
        return "".join(parts)
    return _MISSING
