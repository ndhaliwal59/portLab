"""Deterministic public-API workloads from literal calls in the pinned tests."""
from __future__ import annotations

import ast
import base64
import hashlib
import json
import math
import re
import subprocess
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

    def __init__(self, reason="pinned tests contain no literal public-API calls"):
        self.blocker = {"stage": "discovery", "code": "workloads-missing",
                        "reason": reason,
                        "remedy": "pass a workload manifest before acceleration"}
        super().__init__(self.blocker["reason"])


def _public_packages(spec):
    adapter = getattr(spec, "adapter", None) or {}
    names = [getattr(spec, "package", None), adapter.get("module_name"),
             *adapter.get("modules", [])]
    packages = sorted({name.split(".")[0] for name in names
                       if isinstance(name, str) and _IMPORT.fullmatch(name)})
    if not packages:
        raise WorkloadSourceError()
    return packages


def derive_workload_candidates(spec):
    """Return a bounded pool; execution screening happens in the wheel sandbox."""
    packages = _public_packages(spec)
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
        for package in packages:
            found.extend({**item, "source": relative} for item in _module_calls(tree, package))
    unique = {}
    for item in found:
        key = _call_key(item)
        unique.setdefault(key, {**item, "key": key,
                                "size": len(key[2]) + len(key[3]) + len(key[4])})
    if not unique:
        raise WorkloadSourceError()
    return sorted(unique.values(), key=_candidate_order)[:_MAX_UNIQUE]


def _call_key(item):
    return (item["module"], item["function"],
            json.dumps(item["args"], sort_keys=True, separators=(",", ":")),
            json.dumps(item["kwargs"], sort_keys=True, separators=(",", ":")),
            json.dumps(item.get("scenario"), sort_keys=True, separators=(",", ":")))


def _candidate_order(item):
    # Complete object operation sequences carry more context than isolated
    # constructor/factory calls. Size only breaks ties within that distinction.
    return (not bool(item.get("scenario")), -item["size"], *item["key"])


def select_workloads(candidates):
    from .project_analysis import validate_workloads
    unique = sorted(candidates, key=_candidate_order)
    largest = {}
    for item in unique:
        largest.setdefault((item["module"], item["function"]), item)
    primaries = list(largest.values())[:PRIMARY_LIMIT]
    if not primaries:
        raise WorkloadSourceError("no successful, observable public-API workloads")
    primary_keys = {item["key"] for item in primaries}
    regressions = [item for item in reversed(unique) if item["key"] not in primary_keys][:REGRESSION_LIMIT]
    workloads, counts = [], {}
    for item, role, case in (
            *[(item, "primary", "valid") for item in primaries],
            *[(item, "regression", "boundary") for item in regressions]):
        key = (item["function"], role)
        counts[key] = counts.get(key, 0) + 1
        workloads.append(_workload(item, role, counts[key], case))
    return validate_workloads({"schema_version": 1, "workloads": workloads})


def select_profiled_mix(base_manifest, discovery_manifest, evidence, *,
                        max_primaries=8, max_regressions=4, target_coverage=0.90):
    """Expand an automatically derived mix by newly covered exclusive time.

    The initial primaries are retained in order. Discovery profiles contribute
    coverage by source function; ties use the stable serialized workload key.
    The returned report makes unobserved gaps explicit.
    """
    from .project_analysis import validate_workloads

    base = validate_workloads(base_manifest)
    discovered = validate_workloads(discovery_manifest)
    workloads = {row["id"]: row for row in discovered["workloads"]}
    results = {row.get("id"): row for row in evidence.get("results", [])}

    def call_key(row):
        return (row.get("module"), row.get("function"),
            json.dumps(row.get("args", []), sort_keys=True, separators=(",", ":")),
            json.dumps(row.get("kwargs", {}), sort_keys=True, separators=(",", ":")),
            json.dumps(row.get("scenario"), sort_keys=True, separators=(",", ":")))

    def coverage(workload):
        profile = (results.get(workload["id"]) or {}).get("profile") or {}
        covered = {}
        for hotspot in profile.get("hotspots", []):
            seconds = float(hotspot.get("self_seconds", hotspot.get("exclusive_seconds", 0)) or 0)
            if seconds <= 0:
                continue
            identity = (str(hotspot.get("path", "")), str(hotspot.get("function", "")))
            covered[identity] = covered.get(identity, 0.0) + seconds
        return covered

    candidate_by_key = {call_key(item): item for item in discovered["workloads"]}
    selected = [dict(row) for row in base["workloads"]]
    selected_keys = {call_key(row) for row in selected}
    selected_profiles = []
    for row in selected:
        match = candidate_by_key.get(call_key(row))
        if match:
            selected_profiles.append((row["id"], coverage(match)))
    all_coverage = {}
    for candidate in discovered["workloads"]:
        for key, seconds in coverage(candidate).items():
            all_coverage[key] = max(all_coverage.get(key, 0.0), seconds)
    total = sum(all_coverage.values())
    covered = {}
    for _, row in selected_profiles:
        for key, seconds in row.items():
            covered[key] = max(covered.get(key, 0.0), seconds)

    remaining = [row for row in discovered["workloads"]
                 if call_key(row) not in selected_keys and coverage(row)]
    while len([row for row in selected if row["role"] == "primary"]) < max_primaries and remaining:
        def rank(row):
            gains = coverage(row)
            novel = sum(max(0.0, value - covered.get(key, 0.0)) for key, value in gains.items())
            stable = json.dumps(call_key(row), separators=(",", ":"), ensure_ascii=True)
            return (-novel, stable)
        remaining.sort(key=rank)
        best = remaining.pop(0)
        gains = coverage(best)
        novel = sum(max(0.0, value - covered.get(key, 0.0)) for key, value in gains.items())
        if novel <= 0:
            break
        addition = dict(best)
        addition["role"] = "primary"
        addition["case"] = "valid"
        selected.append(addition)
        selected_keys.add(call_key(best))
        selected_profiles.append((addition["id"], gains))
        for key, seconds in gains.items():
            covered[key] = max(covered.get(key, 0.0), seconds)
        if total and sum(covered.values()) / total >= target_coverage:
            break

    # Keep the primary coverage mix stable. Boundary regressions are selected
    # only from profiled cases that did not make the primary cut.
    regression_pool = [row for row in discovered["workloads"]
                       if call_key(row) not in selected_keys and coverage(row)]
    regression_pool.sort(key=lambda row: (-sum(coverage(row).values()),
        json.dumps(call_key(row), separators=(",", ":"), ensure_ascii=True)))
    regression_slots = max(0, max_regressions - sum(row.get("role") == "regression"
                                                    for row in selected))
    for row in regression_pool[:regression_slots]:
        addition = dict(row)
        addition["role"] = "regression"
        addition["case"] = "boundary"
        selected.append(addition)
    frozen = validate_workloads({"schema_version": 1, "workloads": selected})
    covered_total = sum(covered.values())
    return frozen, {"schema_version": 1, "target_coverage": target_coverage,
        "estimated_coverage": min(1.0, covered_total / total) if total else 0.0,
        "observed_exclusive_seconds": total,
        "covered_exclusive_seconds": covered_total,
        "uncovered_exclusive_seconds": max(0.0, total - covered_total),
        "uncovered_functions": [{"path": path, "function": function,
            "exclusive_seconds": seconds,
            "uncovered_exclusive_seconds": max(0.0, seconds - covered.get((path, function), 0.0))}
            for (path, function), seconds in sorted(all_coverage.items())
            if covered.get((path, function), 0.0) < seconds],
        "selected_primary_count": sum(row["role"] == "primary" for row in frozen["workloads"]),
        "selected_regression_count": sum(row["role"] == "regression" for row in frozen["workloads"])}


def derive_workloads(spec):
    """Static candidates for inspection; live intake additionally screens them."""
    return select_workloads(derive_workload_candidates(spec))


def screen_workload_candidates(spec, candidates, reference_site, *, evidence_path):
    """Observe candidates twice in separate jailed reference-wheel processes.

    Rejected calls remain in the intake evidence. Only successful, stable,
    serializable outcomes enter the performance mix. No candidate code or model
    calls are involved in choosing this fixed workload.
    """
    from .project_analysis import execute_workloads, validate_workloads, ProjectProfiler
    from .project_package import installed_site_hash
    from .runtime import dump
    evidence_path = Path(evidence_path)
    evidence_path.parent.mkdir(parents=True, exist_ok=True)
    probe_path = evidence_path.with_name("workload-probe-input.json")
    if evidence_path.is_symlink() or probe_path.is_symlink():
        raise ValueError("workload screening artifacts must not be symlinks")
    inputs = [candidate.get("workload") or _workload(candidate, "primary", index, "valid")
              for index, candidate in enumerate(candidates, 1)]
    binding = {"source_hash": spec.source_hash,
        "environment_lock_hash": (spec.environment_lock or {}).get("sha256"),
        "installed_site_hash": installed_site_hash(Path(reference_site)),
        "inputs": hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest(),
        "runners": {name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
                    for name in ("project_workloads.py", "project_benchmark.py", "workload_operations.py",
                                 "project_analysis.py")}}
    try:
        cached = json.loads(evidence_path.read_text())
    except (OSError, ValueError):
        cached = {}
    if (cached.get("binding") == binding and len(cached.get("candidates", [])) == len(candidates)
            and any(row.get("accepted") for row in cached["candidates"])):
        return [candidate for candidate, row in zip(candidates, cached["candidates"]) if row["accepted"]]
    accepted, rows = [], []
    profiler = ProjectProfiler(spec, extra_readable=(reference_site,))
    for candidate, item in zip(candidates, inputs):
        manifest = validate_workloads({"schema_version": 1, "workloads": [item]},
                                      require_primary=False)
        dump(probe_path, manifest)
        try:
            observed = execute_workloads(spec, manifest, "reference", samples=2,
                package_root_override=reference_site, timing_mode="smoke", workload_path=probe_path,
                _profiler=profiler, require_primary=False)
        except (ValueError, TypeError, subprocess.TimeoutExpired, RuntimeError) as error:
            # Per-call invalid argument shapes and timeouts should reject one
            # discovery candidate, not abort the whole library scan. A
            # RuntimeError outside the workload's own tagged failure remains
            # an infrastructure error and must escape.
            if (isinstance(error, RuntimeError) and
                    not str(error).startswith(f"reference workload {item['id']} failed:")):
                raise
            rows.append({"workload": item, "source": candidate.get("source"),
                         "accepted": False,
                         "reason": f"{type(error).__name__}: {str(error)[:1000]}"})
            dump(evidence_path, {"schema_version": 1, "binding": binding,
                "source_hash": spec.source_hash,
                "environment_lock_hash": (spec.environment_lock or {}).get("sha256"),
                "reference_site": str(reference_site), "process_observations": 2,
                "complete": False, "candidates": rows})
            continue
        results = observed.get("results", [])
        outcome = results[0].get("result", {}) if len(results) == 1 else {}
        eligible = outcome.get("status") == "return"
        rows.append({"workload": item, "source": candidate.get("source"), "accepted": eligible,
                     "reason": "stable-return" if eligible else "reference-call-did-not-return",
                     "result": outcome})
        if eligible:
            accepted.append(candidate)
        dump(evidence_path, {"schema_version": 1, "binding": binding, "source_hash": spec.source_hash,
        "environment_lock_hash": (spec.environment_lock or {}).get("sha256"),
        "reference_site": str(reference_site), "process_observations": 2,
        "complete": len(rows) == len(candidates), "candidates": rows})
    probe_path.unlink(missing_ok=True)
    if not accepted:
        raise WorkloadSourceError("no successful, stable, observable public-API workloads; "
                                  "see workload-selection.json for rejected candidates")
    return accepted


def derive_discovery_workloads(spec):
    """Build discovery-only cases from safe, literal source evidence.

    This intentionally returns its own manifest and provenance table. The
    acceptance workload file is never read or rewritten here. Unsupported files
    are recorded as unavailable evidence rather than imported or executed.
    """
    from .project_analysis import validate_workloads

    packages = _public_packages(spec)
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
                if isinstance(item, dict):
                    found.append({"module": item["module"], "function": item["function"],
                        "args": item.get("args", []), "kwargs": item.get("kwargs", {}),
                        **({"scenario": item["scenario"]} if isinstance(item.get("scenario"), dict) else {}),
                        "explicit_workload": item,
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
        for package in packages:
            for item in _module_calls(tree, package):
                found.append({**item, "source": relative, "source_kind": kind,
                              "weight": default_weight})
    unique = {}
    for item in found:
        key = (item["module"], item["function"],
               json.dumps(item["args"], sort_keys=True, separators=(",", ":")),
               json.dumps(item["kwargs"], sort_keys=True, separators=(",", ":")),
               json.dumps(item.get("scenario"), sort_keys=True, separators=(",", ":")))
        origin = (item["source_kind"], item["source"])
        if key not in unique:
            unique[key] = {**item, "key": key, "origins": {}}
        prior = unique[key]
        # Repeated identical calls in one source already counted once. Merge
        # cross-file duplicates while preserving every source and its weight.
        prior["origins"].setdefault(origin, item["weight"])
        if origin < (prior["source_kind"], prior["source"]):
            prior.update(source_kind=item["source_kind"], source=item["source"])
    # The cap bounds evidence size only; unlike the old selector it does not
    # cap the number of files or selected implementation tasks.
    ordered = sorted(unique.values(), key=lambda row: (row["module"], row["function"], row["key"][2],
                                                        row["key"][3], row["key"][4]))[:_MAX_UNIQUE]
    if not ordered:
        raise WorkloadSourceError()
    workloads, provenance = [], []
    counts = {}
    for item in ordered:
        counts[item["function"]] = counts.get(item["function"], 0) + 1
        identifier = re.sub(r"[^A-Za-z0-9_.-]", "-", f"discovery-{item['function']}-{counts[item['function']]}")[:80]
        workload = ({key: value for key, value in item["explicit_workload"].items()
                     if key in {"id", "module", "function", "role", "args", "kwargs",
                         "native_observation_module", "native_calls_per_call", "native_required",
                         "projection", "case", "consume_result", "scenario"}}
                    if item.get("explicit_workload") else _workload(
                        item, "primary", counts[item["function"]], "valid"))
        # Discovery observes complete public results, including iterator APIs.
        # This only changes the derived discovery manifest.
        workload["consume_result"] = True
        if "scenario" in item:
            workload["scenario"] = item["scenario"]
        workload["id"] = identifier if _ID.fullmatch(identifier) else f"discovery-{len(workloads) + 1}"
        workloads.append(workload)
        provenance.append({"id": workload["id"], "source": item["source"],
                           "source_kind": item["source_kind"],
                           "importance_weight": sum(item["origins"].values()),
                           "sources": [{"source_kind": kind, "source": source, "importance_weight": weight}
                                       for (kind, source), weight in sorted(item["origins"].items())]})
    manifest = validate_workloads({"schema_version": 1, "workloads": workloads})
    return {"manifest": manifest, "provenance": provenance,
            "unavailable_sources": sorted(unavailable, key=lambda row: (row["source"], row["reason"]))}


def _workload(item, role, index, case):
    identifier = f"{item['function']}-{role}-{index}"
    identifier = re.sub(r"[^A-Za-z0-9_.-]", "-", identifier)[:80]
    if not _ID.fullmatch(identifier):
        identifier = f"call-{role}-{index}"
    workload = {"id": identifier, "module": item["module"], "function": item["function"],
            "role": role, "args": item["args"], "kwargs": item["kwargs"],
            "native_observation_module": item["module"], "native_calls_per_call": 1,
            "native_required": True, "projection": [], "case": case, "consume_result": True}
    if "scenario" in item:
        workload["scenario"] = item["scenario"]
    return workload


def _module_calls(tree, package):
    bound = {}
    env = {}
    found = []
    _scan_stmts(tree.body, bound, env, package, found, raises=False)
    found.extend(_operation_calls(tree, package))
    return found


def _scan_function(fn, bound, env, package, found):
    local_bound = dict(bound)
    _collect_imports(fn.body, package, local_bound)
    positional = [*fn.args.posonlyargs, *fn.args.args]
    for arg, default in zip(positional[-len(fn.args.defaults):], fn.args.defaults):
        resolved = _resolve(ast.Call(func=default, args=[], keywords=[]), bound, package)
        if resolved:
            local_bound[arg.arg] = ("call", *resolved)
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
        if not isinstance(names, (list, tuple)) or not names or any(type(name) is not str or not name.isidentifier() for name in names):
            continue
        if not isinstance(values, (list, tuple)) or not values:
            continue
        rows = []
        for item in values:
            if len(names) == 1:
                rows.append({names[0]: item})
            elif isinstance(item, (list, tuple)) and len(item) == len(names):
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
    return bool(parts) and parts[-1] in {"raises", "assertRaises", "assertRaisesRegex"}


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
        args.append(_tag_input(value))
    kwargs = {}
    for keyword in node.keywords:
        if not keyword.arg.isidentifier():
            return None
        value = _eval(keyword.value, env)
        if value is _MISSING:
            return None
        kwargs[keyword.arg] = _tag_input(value)
    return args, kwargs


def _eval(node, env):
    if isinstance(node, ast.Constant):
        value = node.value
        if type(value) in (str, int, bool, bytes) or value is None:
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
        if type(left) is type(right) and type(left) in (str, bytes):
            return left + right
        if type(left) is int and type(right) is int:
            return left + right
        return _MISSING
    if isinstance(node, (ast.List, ast.Tuple)):
        values = [_eval(item, env) for item in node.elts]
        if any(item is _MISSING for item in values):
            return _MISSING
        return tuple(values) if isinstance(node, ast.Tuple) else values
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


def _tag_input(value):
    if type(value) is bytes:
        return {"$portlab": "bytes", "base64": base64.b64encode(value).decode("ascii")}
    if type(value) is tuple:
        return {"$portlab": "tuple", "items": [_tag_input(item) for item in value]}
    if type(value) is list:
        return [_tag_input(item) for item in value]
    if type(value) is dict:
        return {key: _tag_input(item) for key, item in value.items()}
    return value


def _operation_calls(tree, package):
    """Translate supported straight-line test sequences, without importing tests.

    Unsupported control flow ends a sequence; no statements after it are
    spliced into a different setup. Fixtures and callbacks require explicit
    scenarios until a declarative representation is available.
    """
    from .workload_operations import MAX_STEPS, validate_operations
    global_bound, global_env = {}, {}
    _collect_imports(tree.body, package, global_bound)
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            value = _eval(stmt.value, global_env)
            if value is not _MISSING:
                global_env[stmt.targets[0].id] = value
    found = []

    def scan(fn, bound):
        if not isinstance(fn, ast.FunctionDef) or not fn.name.startswith("test"):
            return
        for case in _parametrize_cases(fn, global_env):
            local_bound, env = dict(bound), {**global_env, **case}
            _collect_imports(fn.body, package, local_bound)
            refs, setup, run = set(), [], []
            origin = None
            evidence = 0

            def expr(node):
                if isinstance(node, ast.Name) and node.id in refs:
                    return {"ref": node.id}
                value = _eval(node, env)
                if value is not _MISSING:
                    return {"literal": _tag_input(value)}
                if isinstance(node, ast.Call):
                    args = [expr(arg) for arg in node.args]
                    if any(kw.arg is None for kw in node.keywords):
                        raise ValueError("unpacked call")
                    kwargs = {kw.arg: expr(kw.value) for kw in node.keywords}
                    if isinstance(node.func, ast.Name) and node.func.id in {
                            "len", "list", "tuple", "dict", "sorted", "bool", "str"}:
                        if kwargs:
                            raise ValueError("unsupported builtin keywords")
                        return {"builtin": node.func.id, "args": args}
                    return {"call": expr(node.func), "args": args, "kwargs": kwargs}
                resolved = _resolve(ast.Call(func=node, args=[], keywords=[]), local_bound, package)
                if resolved:
                    return {"api": {"module": resolved[0], "name": resolved[1]}}
                if isinstance(node, ast.Attribute) and not node.attr.startswith("_"):
                    return {"attribute": expr(node.value), "name": node.attr}
                if isinstance(node, ast.Subscript):
                    # Preserve subscription of typed constructors; don't silently
                    # erase a library's __class_getitem__ behavior.
                    base = expr(node.value)
                    if "api" in base:
                        types = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
                        if any(not isinstance(arg, ast.Name) for arg in types):
                            raise ValueError("unsupported generic types")
                        return {"generic": base, "types": [arg.id for arg in types]}
                    return {"index": base, "key": expr(node.slice)}
                if (isinstance(node, ast.Compare) and len(node.ops) == 1 and
                        isinstance(node.ops[0], (ast.In, ast.NotIn))):
                    return {"compare": "in" if isinstance(node.ops[0], ast.In) else "not_in",
                            "left": expr(node.left), "right": expr(node.comparators[0])}
                raise ValueError("unsupported expression")

            def depends(node):
                return any(isinstance(child, ast.Name) and child.id in refs for child in ast.walk(node))

            def capture(node):
                nonlocal evidence
                if depends(node):
                    run.append({"capture": expr(node)})
                    evidence += 1

            for stmt in fn.body:
                try:
                    if len(setup) + len(run) >= MAX_STEPS - 4:
                        break
                    if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                        continue
                    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
                        continue
                    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                        target, value = stmt.targets[0], stmt.value
                        if isinstance(target, ast.Name):
                            translated = expr(value)
                            literal = _eval(value, env)
                            if literal is not _MISSING:
                                # Never substitute an old literal for a newly
                                # constructed/mutated receiver.
                                env[target.id] = literal
                            else:
                                env.pop(target.id, None)
                            if origin is None and isinstance(value, ast.Call):
                                constructor = value.func.value if isinstance(value.func, ast.Subscript) else value.func
                                origin = _resolve(ast.Call(func=constructor, args=[], keywords=[]), local_bound, package)
                            if origin is None:
                                continue
                            step = {"assign": target.id, "value": translated}
                            # A call on an existing receiver is workload work,
                            # even when the test assigns its result before the
                            # first assertion. Keep only construction and input
                            # preparation outside the timed region.
                            timed = bool(run) or (literal is _MISSING and depends(value))
                            (run if timed else setup).append(step)
                            refs.add(target.id)
                        elif isinstance(target, ast.Subscript) and depends(target.value):
                            run.append({"setitem": expr(target.value), "key": expr(target.slice),
                                        "value": expr(value)})
                        else:
                            break
                    elif isinstance(stmt, ast.Delete) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Subscript):
                        target = stmt.targets[0]
                        run.append({"delitem": expr(target.value), "key": expr(target.slice)})
                    elif isinstance(stmt, ast.Assert):
                        test = stmt.test
                        if isinstance(test, ast.Compare) and not any(isinstance(op, (ast.In, ast.NotIn)) for op in test.ops):
                            for node in [test.left, *test.comparators]:
                                capture(node)
                        else:
                            capture(test)
                    elif isinstance(stmt, ast.Expr):
                        value = stmt.value
                        if (isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
                                and isinstance(value.func.value, ast.Name) and value.func.value.id == "self"
                                and value.func.attr in {"assertEqual", "assertNotEqual", "assertIs", "assertIsNot",
                                    "assertTrue", "assertFalse", "assertIsNone", "assertIsNotNone"}):
                            for node in value.args:
                                capture(node)
                        elif (isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
                                and isinstance(value.func.value, ast.Name) and value.func.value.id == "self"
                                and value.func.attr in {"assertIn", "assertNotIn"} and len(value.args) == 2):
                            capture(ast.Compare(left=value.args[0], ops=[ast.In()], comparators=[value.args[1]]))
                        elif depends(value):
                            run.append({"evaluate": expr(value)})
                        else:
                            break
                    else:
                        # With/try/loops/fixtures need their complete semantics;
                        # retain only the independently observable prefix.
                        break
                except (ValueError, TypeError, KeyError):
                    break
            if origin and evidence and run:
                program = {"kind": "operations", "setup": setup, "run": run}
                try:
                    validate_operations(program, package)
                except ValueError:
                    continue
                found.append({"module": origin[0], "function": origin[1], "args": [], "kwargs": {},
                              "scenario": program})

    def walk(stmts, bound):
        local_bound = dict(bound)
        _collect_imports(stmts, package, local_bound)
        for node in stmts:
            if isinstance(node, ast.ClassDef):
                walk(node.body, local_bound)
            elif isinstance(node, ast.FunctionDef):
                scan(node, local_bound)
    walk(tree.body, global_bound)
    return found
