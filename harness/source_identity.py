"""Resolve profile frames to pinned library source identities."""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
import math
from pathlib import Path
import platform
import sys
import tokenize


ANONYMOUS_FRAMES = ("<lambda>", "<listcomp>", "<setcomp>", "<dictcomp>", "<genexpr>")
ANONYMOUS_KINDS = {
    ast.Lambda: "<lambda>",
    ast.ListComp: "<listcomp>",
    ast.SetComp: "<setcomp>",
    ast.DictComp: "<dictcomp>",
    ast.GeneratorExp: "<genexpr>",
}
PROFILE_EVIDENCE_VERSION = 4
PROFILER_LIMITS = {
    "profiler": "cProfile",
    "threads": "enabling_thread_only",
    "child_processes": "not_included",
    "repetition": "single_shot",
}
_HARNESS_DIR = Path(__file__).resolve().parent
_HARNESS_FRAME_CACHE = {}


def python_identity():
    return platform.python_version()


def profile_metadata(scope, instrumentation="none"):
    return {
        "profile_scope": scope,
        "python": python_identity(),
        "profiler_limits": dict(PROFILER_LIMITS),
        "profile_evidence_version": PROFILE_EVIDENCE_VERSION,
        "instrumentation_mode": instrumentation,
    }


def profile_evidence_current(record):
    if not isinstance(record, dict):
        return False
    return (record.get("profile_evidence_version") == PROFILE_EVIDENCE_VERSION and
            record.get("python") == python_identity())


def _adapter(spec):
    return getattr(spec, "adapter", None) or {}


def safe_relative(path):
    if not isinstance(path, str) or not path:
        return None
    relative = Path(path)
    if relative.is_absolute() or ".." in relative.parts:
        return None
    return relative.as_posix()


def is_harness_frame(filename):
    if not filename:
        return False
    cached = _HARNESS_FRAME_CACHE.get(filename)
    if cached is not None:
        return cached
    path = Path(filename)
    try:
        # cProfile records absolute loaded paths. Resolving every stdlib and
        # dependency frame makes per-test profiling slower than the suite timeout.
        if path.is_absolute() and not path.is_relative_to(_HARNESS_DIR):
            result = False
        else:
            path = path.resolve()
            result = path.is_relative_to(_HARNESS_DIR)
    except (OSError, ValueError):
        result = False
    _HARNESS_FRAME_CACHE[filename] = result
    return result


def library_prefixes(spec):
    adapter = _adapter(spec)
    import_root = Path(getattr(spec, "import_root", "") or ".")
    files = set()
    prefixes = []
    if adapter.get("module_file"):
        files.add(Path(adapter["module_file"]).as_posix())
        return files, prefixes
    packages = adapter.get("modules") or ([getattr(spec, "package", "")] if getattr(spec, "package", None) else [])
    for package in packages:
        if not package:
            continue
        prefix = (import_root / Path(*str(package).split("."))).as_posix().strip(".")
        prefixes.append(prefix.rstrip("/") + "/")
        prefixes.append(prefix)
    return files, prefixes


def test_collection_roots(spec):
    """Roots pytest or unittest collect from. They are not test-source identities."""
    roots = []
    seen = set()
    contract = getattr(spec, "contract", None) or {}
    configured = [*(_adapter(spec).get("test_roots") or []),
                  *((contract.get("tests") or {}).get("roots") or [])]
    for root in configured:
        normalized = "." if root == "." else safe_relative(root)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        roots.append(normalized)
    return roots


def _path_under(path, root):
    return path == root or path.startswith(root.rstrip("/") + "/")


def _test_named_file(path):
    name = Path(path).name
    return (name.startswith("test_") and name.endswith(".py")) or name.endswith("_test.py")


def _dedicated_test_directory(path):
    parts = Path(path).parts
    if not parts:
        return False
    directories = parts[:-1]
    if parts[-1] in {"test", "tests"}:
        directories = parts
    return any(part in {"test", "tests"} for part in directories)


def _root_contains_library(root, spec):
    """True when a collection root equals or contains an import package."""
    if root in {"", "."}:
        return True
    files, prefixes = library_prefixes(spec)
    root_prefix = root.rstrip("/") + "/"
    for prefix in prefixes:
        package = prefix.rstrip("/")
        if package and (package == root or package.startswith(root_prefix)):
            return True
    for module_file in files:
        if module_file == root or module_file.startswith(root_prefix):
            return True
    return False


def source_classification(spec, relative):
    """Why a path is test source, or None when it can still be library code.

    Collection roots that equal or contain the import package do not classify
    that package. Explicit files, support files, test directories, test-named
    files, and ordinary external roots still do.
    """
    path = safe_relative(relative)
    if path is None:
        return None
    selected = {safe_relative(item) for item in (getattr(spec, "tests", None) or [])
                if isinstance(item, str)}
    selected.discard(None)
    if path in selected:
        return "explicit_test_file"
    contract = getattr(spec, "contract", None) or {}
    for item in (contract.get("tests") or {}).get("support_paths") or []:
        normalized = safe_relative(item)
        if normalized and _path_under(path, normalized):
            return "test_support_file"
    if _dedicated_test_directory(path):
        return "dedicated_test_directory"
    if _test_named_file(path):
        return "test_named_file"
    for root in test_collection_roots(spec):
        if _path_under(path, root) and not _root_contains_library(root, spec):
            return "external_test_root"
    return None


def is_test_path(spec, relative):
    return source_classification(spec, relative) is not None


def is_library_path(spec, relative):
    """True when a relative path is the configured module or under an import package."""
    path = safe_relative(relative)
    if path is None:
        return False
    files, prefixes = library_prefixes(spec)
    if path in files:
        return True
    return any(path == prefix.rstrip("/") or path.startswith(prefix) for prefix in prefixes
               if prefix.endswith("/")) or any(path == prefix for prefix in prefixes)


def is_library_source(spec, relative):
    path = safe_relative(relative)
    if path is None or source_classification(spec, path):
        return False
    return is_library_path(spec, path)


def map_installed_path(spec, installed_relative):
    path = safe_relative(installed_relative if isinstance(installed_relative, str)
                         else Path(installed_relative).as_posix())
    if path is None:
        return None
    installed = Path(path)
    adapter = _adapter(spec)
    if adapter.get("module_file"):
        module_file = Path(adapter["module_file"])
        if installed.name == module_file.name:
            return module_file.as_posix()
        return None
    modules = adapter.get("modules") or ([getattr(spec, "package", "")] if getattr(spec, "package", None) else [])
    import_root = Path(getattr(spec, "import_root", "") or ".")
    for module in modules:
        if not module:
            continue
        prefix = Path(*str(module).split("."))
        try:
            suffix = installed.relative_to(prefix)
        except ValueError:
            continue
        mapped = (import_root / prefix / suffix).as_posix()
        return mapped
    return None


def map_profile_filename(spec, filename, *, installed_root=None, project_root=None):
    if not filename or filename in {"~", "{built-in}"}:
        return None
    try:
        path = Path(filename)
    except TypeError:
        return None
    if installed_root is not None:
        installed = Path(installed_root).resolve()
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if resolved.is_relative_to(installed):
            return map_installed_path(spec, resolved.relative_to(installed).as_posix())
    if project_root is not None:
        root = Path(project_root).resolve()
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if resolved.is_relative_to(root):
            return safe_relative(resolved.relative_to(root).as_posix())
    return map_installed_path(spec, path.as_posix())


def pinned_source_file(spec, reference_root, relative):
    path = safe_relative(relative)
    if path is None:
        return None
    root = Path(reference_root)
    source = root / path
    try:
        if not source.is_file() or source.is_symlink():
            return None
        resolved = source.resolve()
        if not resolved.is_relative_to(root.resolve()):
            return None
    except OSError:
        return None
    return source


def parse_source(path):
    path = Path(path)
    try:
        with tokenize.open(path) as handle:
            return ast.parse(handle.read(), filename=str(path))
    except (OSError, SyntaxError, UnicodeError, tokenize.TokenError):
        return None


@dataclass
class IndexedRegion:
    kind: str
    name: str
    qualname: str
    lineno: int
    span_start: int
    end_lineno: int
    node: ast.AST
    named_owner: IndexedRegion | None = None


@dataclass
class SourceIndex:
    path: str
    regions: list = field(default_factory=list)

    def match(self, name, line):
        if not isinstance(name, str) or not isinstance(line, int):
            return None
        containing = [region for region in self.regions
                      if region.span_start <= line <= region.end_lineno
                      and (region.name == name or region.qualname == name)]
        if not containing:
            return None
        # A qualified monitoring key must not collapse onto a different
        # function that happens to share the simple name.
        exact = [region for region in containing if region.qualname == name]
        pool = exact or containing
        return min(pool, key=lambda region: (
            region.end_lineno - region.span_start, -region.span_start, region.lineno))


def _span_start(node):
    decorators = getattr(node, "decorator_list", None) or []
    if decorators:
        return min(item.lineno for item in decorators if hasattr(item, "lineno"))
    return node.lineno


def _end_line(node):
    return getattr(node, "end_lineno", node.lineno) or node.lineno


def index_tree(tree, path=""):
    regions = []

    def qualify(scope, name):
        if not scope:
            return name
        kind, prefix = scope[-1]
        if kind == "function":
            return f"{prefix}.<locals>.{name}"
        return f"{prefix}.{name}"

    def visit(node, scope, named_owner):
        if isinstance(node, ast.ClassDef):
            qualname = qualify(scope, node.name)
            region = IndexedRegion(
                kind="class_body", name=node.name, qualname=qualname, lineno=node.lineno,
                span_start=_span_start(node), end_lineno=_end_line(node), node=node,
                named_owner=named_owner)
            regions.append(region)
            nested = [*scope, ("class", qualname)]
            for child in node.body:
                visit(child, nested, named_owner)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qualname = qualify(scope, node.name)
            kind = "async_function" if isinstance(node, ast.AsyncFunctionDef) else "function"
            region = IndexedRegion(
                kind=kind, name=node.name, qualname=qualname, lineno=node.lineno,
                span_start=_span_start(node), end_lineno=_end_line(node), node=node,
                named_owner=named_owner)
            regions.append(region)
            nested = [*scope, ("function", qualname)]
            for child in ast.iter_child_nodes(node):
                visit(child, nested, region)
            return
        kind = ANONYMOUS_KINDS.get(type(node))
        if kind is not None:
            qualname = qualify(scope, kind)
            regions.append(IndexedRegion(
                kind=kind, name=kind, qualname=qualname, lineno=node.lineno,
                span_start=node.lineno, end_lineno=_end_line(node), node=node,
                named_owner=named_owner))
        for child in ast.iter_child_nodes(node):
            visit(child, scope, named_owner)

    visit(tree, [], None)
    return SourceIndex(path=path, regions=regions)


def index_source(path):
    tree = parse_source(path)
    if tree is None:
        return None
    return index_tree(tree, Path(path).as_posix())


@dataclass
class Identity:
    path: str
    name: str
    qualname: str
    lineno: int
    kind: str
    node: ast.AST


def identity_id(identity):
    return f"{identity.path}::{identity.qualname}::{identity.lineno}"


@dataclass
class FrameMatch:
    identity: Identity | None = None
    contributor: dict | None = None
    diagnostic: dict | None = None


def _identity_from_region(path, region):
    return Identity(path=path, name=region.name, qualname=region.qualname,
                    lineno=region.lineno, kind=region.kind, node=region.node)


def _ambiguous_module_anonymous(index, region):
    if region.named_owner is not None or region.kind not in ANONYMOUS_FRAMES:
        return False
    siblings = [item for item in index.regions
                if item.kind == region.kind and item.lineno == region.lineno
                and item.named_owner is None]
    return len(siblings) > 1


def match_frame(index, name, line, *, path):
    if name == "<module>":
        return FrameMatch(diagnostic={"code": "module_init", "path": path, "line": line,
                                      "function": name})
    if index is None:
        return FrameMatch(diagnostic={"code": "unresolved_source", "path": path, "line": line,
                                      "function": name})
    region = index.match(name, line)
    if region is None:
        return FrameMatch(diagnostic={"code": "unresolved_source", "path": path, "line": line,
                                      "function": name})
    if region.kind == "class_body":
        return FrameMatch(diagnostic={"code": "class_body", "path": path, "line": line,
                                      "function": name, "qualname": region.qualname})
    if region.kind in ANONYMOUS_FRAMES:
        if region.named_owner is None:
            if _ambiguous_module_anonymous(index, region):
                return FrameMatch(diagnostic={
                    "code": "ambiguous_anonymous_region", "path": path, "line": line,
                    "function": name})
            return FrameMatch(identity=_identity_from_region(path, region))
        owner = region.named_owner
        return FrameMatch(
            identity=_identity_from_region(path, owner),
            contributor={"kind": region.kind, "path": path, "line": region.lineno,
                         "qualname": region.qualname})
    return FrameMatch(identity=_identity_from_region(path, region))


def load_index(cache, spec, reference_root, relative):
    if relative in cache:
        return cache[relative]
    source = pinned_source_file(spec, reference_root, relative)
    if source is None:
        cache[relative] = None
        return None
    cache[relative] = index_source(source)
    if cache[relative] is not None:
        cache[relative].path = relative
    return cache[relative]


def frame_sort_key(row):
    path = str(row.get("path") or row.get("source_path") or "")
    line = row.get("line") if isinstance(row.get("line"), int) else 0
    function = str(row.get("function") or "")
    qualname = str(row.get("qualname") or "")
    return path, line, function, qualname


def sorted_frames(rows):
    return sorted(rows or [], key=frame_sort_key)


def fsum_seconds(values):
    return math.fsum(float(value) for value in values)


def _kept_profile_path(path: Path, keep) -> bool:
    for item in keep:
        if path == item or (item.suffix == "" and path.is_relative_to(item)):
            return True
    return False


def collect_profile_rows(stats, *, root=None, keep_under=None):
    """Turn pstats into hotspots plus a non-harness exclusive total."""
    total_parts = []
    rows = []
    items = sorted(stats.stats.items(), key=lambda item: (
        str(item[0][0] or ""), int(item[0][1] or 0), str(item[0][2] or "")))
    root = Path(root).resolve() if root is not None else None
    keep = [Path(item).resolve() for item in keep_under] if keep_under else None
    resolved = {}
    for (filename, line, name), (_primitive, calls, own, cumulative, _callers) in items:
        if is_harness_frame(filename):
            continue
        total_parts.append(own)
        if root is None or not filename:
            continue
        # pstats uses these names for builtin and frozen code. Resolving them
        # makes them look like files inside the working directory.
        if filename[0] in "<{~":
            continue
        if filename not in resolved:
            path = Path(filename)
            try:
                if path.is_absolute():
                    if keep is not None:
                        if not _kept_profile_path(path, keep):
                            path = None
                    elif not path.is_relative_to(root):
                        path = None
                if path is not None:
                    path = path.resolve()
                    if not path.is_relative_to(root):
                        path = None
            except (OSError, ValueError):
                path = None
            resolved[filename] = path
        path = resolved[filename]
        if path is None:
            continue
        rows.append({"path": path.relative_to(root).as_posix(), "line": line,
                     "function": name, "calls": calls, "self_seconds": own,
                     "cumulative_seconds": cumulative})
    rows.sort(key=frame_sort_key)
    return {"hotspots": rows, "profile_total_seconds": math.fsum(total_parts)}


def combine_hotspots(profiles):
    buckets = {}
    ordered_keys = []
    for profile in profiles:
        for row in sorted_frames((profile or {}).get("hotspots", [])):
            key = (row.get("path") or row.get("source_path") or "",
                   row.get("line") if isinstance(row.get("line"), int) else 0,
                   row.get("function") or "")
            if key not in buckets:
                buckets[key] = {"path": key[0], "line": key[1], "function": key[2],
                                "calls": 0, "self_parts": [], "cumulative_seconds": 0.0}
                ordered_keys.append(key)
            bucket = buckets[key]
            bucket["calls"] += int(row.get("calls") or 0)
            try:
                exclusive = float(row.get("self_seconds") or 0)
            except (TypeError, ValueError):
                exclusive = 0.0
            bucket["self_parts"].append(exclusive)
            try:
                cumulative = float(row.get("cumulative_seconds") or 0)
            except (TypeError, ValueError):
                cumulative = 0.0
            bucket["cumulative_seconds"] = max(bucket["cumulative_seconds"], cumulative)
    rows = []
    for key in ordered_keys:
        bucket = buckets[key]
        rows.append({"path": bucket["path"], "line": bucket["line"],
                     "function": bucket["function"], "calls": bucket["calls"],
                     "self_seconds": math.fsum(bucket["self_parts"]),
                     "cumulative_seconds": bucket["cumulative_seconds"]})
    rows.sort(key=frame_sort_key)
    return rows


def ensure_harness_import_path():
    root = str(_HARNESS_DIR.parent)
    if root not in sys.path:
        sys.path.insert(0, root)
    return root
