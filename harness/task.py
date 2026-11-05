"""Harness-owned task preparation and extension registration."""
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import shutil
from .domains import generate_tests
from .git import Git
from .runtime import ROOT, dump


@dataclass
class Task:
    id: str
    module: str
    root: Path
    base: str
    outputs: list[str]
    mapped_tests: list[str]
    functions: list[str]
    symbol: str
    shim: str
    rust_file: str
    registration: str = "rust/src/lib.rs"
    project: str = "netaddr"

    def metadata(self):
        return {**asdict(self), "root": str(self.root)}

    @classmethod
    def restore(cls, metadata):
        return cls(**{**metadata, "root": Path(metadata["root"])})


def prepare(root, module, run_id):
    if module.startswith("sqlparse."):
        return prepare_sqlparse(root, module, run_id)
    selected_function = None
    if ":" in module:
        module, selected_function = module.split(":", 1)
        if not selected_function:
            raise ValueError("function-scoped tasks require a function name")
    apis = json.loads((root / "docs/analysis/api_map.json").read_text())
    if module not in apis:
        raise ValueError("module is not in the pinned API map")
    order = json.loads((root / "docs/analysis/port_order.json").read_text())
    unit = next(u for u in order if module in u["modules"])
    if unit["cycle"] and not selected_function:
        raise ValueError("multi-module cycle units require a later task type")
    entries = apis[module]["entries"]
    if selected_function:
        entries = [entry for entry in entries if entry["kind"] == "function" and entry["name"] == selected_function]
        if not entries:
            raise ValueError(f"{module}.{selected_function} is not a declared pure function")
    functions = [e["name"] for e in entries if e["kind"] == "function"]
    if not functions:
        raise ValueError("module has no declared pure-function domains")
    tests = generate_tests(module, functions)  # Fail before creating worktrees on unsupported domains.
    worktree, base = Git(root).create_task(run_id)
    symbol = module.replace(".", "_") + ("_" + selected_function if selected_function else "")
    shim = "work/" + apis[module]["path"]
    rust_file = f"rust/src/ports/{symbol}.rs"
    notes = f"notes/{symbol}.md"
    mapped = json.loads((root / "docs/analysis/testmap.json").read_text())
    selected = [str(Path("work") / name) if name.startswith("netaddr/") else name
                for name, data in mapped.items() if module in data["modules"] or data["uncertain"]]
    task = Task(run_id, module, worktree, base, [rust_file, shim, notes], sorted(selected), functions, symbol, shim, rust_file)
    for path in [worktree / rust_file, worktree / notes]:
        path.parent.mkdir(parents=True, exist_ok=True)
    (worktree / rust_file).write_text((root / f"docs/analysis/stubs/{module.replace('.', '/')}.rs").read_text())
    (worktree / notes).write_text("# Port notes\n")
    archive = worktree / "work/netaddr/_orig" / Path(apis[module]["path"]).relative_to("netaddr")
    archive.parent.mkdir(parents=True, exist_ok=True)
    for parent in [archive.parent, *archive.parent.parents]:
        if parent == worktree / "work/netaddr":
            break
        (parent / "__init__.py").touch(exist_ok=True)
    shutil.copyfile(root / "upstream" / apis[module]["path"], archive)
    bundle = worktree / "runs/bundle"
    bundle.mkdir(parents=True)
    (bundle / "source.py").write_text((root / "upstream" / apis[module]["path"]).read_text())
    (bundle / "differential_test.py").write_text(tests)
    (bundle / "PORTING.md").write_text((root / "PORTING.md").read_text())
    api_entry = dict(apis[module])
    if selected_function:
        api_entry["entries"] = [entry for entry in api_entry["entries"]
                                 if entry.get("kind") == "function" and entry.get("name") == selected_function]
    dump(bundle / "api.json", api_entry)
    dump(bundle / "task.json", task.metadata())
    update_registration(worktree, task)
    if selected_function:
        # A function-scoped task keeps the rest of the Python module intact and
        # overlays only the selected export with its compiled Rust binding.
        shim_path = worktree / shim
        shim_path.parent.mkdir(parents=True, exist_ok=True)
        source_shim = root / "work" / apis[module]["path"]
        content = source_shim.read_text()
        content += (f"\n\n# PortLab function binding for {selected_function}.\n"
                    f"from netaddr._netaddr_rs import {symbol} as _portlab_native\n"
                    f"{selected_function} = _portlab_native.{selected_function}\n"
                    "del _portlab_native\n")
        shim_path.write_text(content)
    return task


def prepare_sqlparse(root, module, run_id):
    """Create a SQLParse function task in the same isolated M4 worktree."""
    if module not in {"sqlparse.keywords", "sqlparse.keywords:find_delimited_spans"}:
        raise ValueError("the SQLParse pilot supports only sqlparse.keywords.find_delimited_spans")
    module = "sqlparse.keywords"
    selected_function = "find_delimited_spans"
    worktree, base = Git(root).create_task(run_id)
    symbol = "sqlparse_keywords_find_delimited_spans"
    shim = "pilots/sqlparse/candidate/sqlparse/keywords.py"
    rust_file = "pilots/sqlparse/native/src/lib.rs"
    notes = "pilots/sqlparse/notes.md"
    test_file = "pilots/sqlparse/test_native.py"
    mapped = ["pilots/sqlparse/test_native.py", "pilots/sqlparse/reference/tests"]
    task = Task(run_id, module, worktree, base, [rust_file, shim, notes, test_file], mapped,
                [selected_function], symbol, shim, rust_file, project="sqlparse")

    source = root / "pilots/sqlparse/reference/sqlparse/keywords.py"
    target = worktree / shim
    target.write_bytes(source.read_bytes())
    (worktree / rust_file).write_text(
        "use pyo3::prelude::*;\n\n"
        "#[pymodule]\n"
        "fn _sqlparse_rs(_module: &Bound<'_, PyModule>) -> PyResult<()> {\n"
        "    Ok(())\n"
        "}\n"
    )
    (worktree / notes).write_text("# SQLParse pilot port notes\n")

    bundle = worktree / "runs/bundle"
    bundle.mkdir(parents=True)
    (bundle / "source.py").write_text(source.read_text())
    (bundle / "differential_test.py").write_text(
        (root / test_file).read_text()
    )
    (bundle / "PORTING.md").write_text(
        (root / "pilots/sqlparse/PORTING_SQLPARSE.md").read_text()
    )
    api = {
        "module": module,
        "path": str(source.relative_to(root)),
        "summary": "Locate dollar-quoted literal and multiline-comment spans before tokenization.",
        "entries": [{
            "kind": "function",
            "name": selected_function,
            "signature": "find_delimited_spans(text)",
            "description": "Return the upstream DelimitedSpans object with the same opener and closer maps.",
        }],
        "constraints": [
            "Implement only the ASCII fast path; Unicode text remains in the Python reference path.",
            "Preserve exact opener positions, token types, tags, closer ordering, and lazy resolution.",
            "The candidate wrapper must preserve the existing Python DelimitedSpans class and _NO_SPANS singleton.",
        ],
    }
    dump(bundle / "api.json", api)
    dump(bundle / "task.json", task.metadata())
    return task


def update_registration(root, task):
    registry_file = root / "rust/ported.json"
    registry = json.loads(registry_file.read_text()) if registry_file.exists() else {}
    registry[task.module] = task.symbol
    dump(registry_file, registry)
    lines = ['#![forbid(unsafe_code)]', '#![deny(clippy::unwrap_used, clippy::expect_used, clippy::panic)]',
             'use pyo3::prelude::*;', 'mod sanity;']
    for symbol in sorted(registry.values()):
        lines += [f'#[path = "ports/{symbol}.rs"]', f'mod {symbol};']
    lines += ['#[pymodule]', "fn _netaddr_rs(m: &Bound<'_, PyModule>) -> PyResult<()> {",
              '    m.add_function(wrap_pyfunction!(sanity::int_to_words, m)?)?;']
    for symbol in sorted(registry.values()):
        lines += [f'    let sub = PyModule::new(m.py(), "{symbol}")?;', f'    {symbol}::register(&sub)?;', '    m.add_submodule(&sub)?;']
    lines += ['    Ok(())', '}', '']
    (root / "rust/src/lib.rs").write_text("\n".join(lines))
