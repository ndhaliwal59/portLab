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

    def metadata(self):
        return {**asdict(self), "root": str(self.root)}

    @classmethod
    def restore(cls, metadata):
        return cls(**{**metadata, "root": Path(metadata["root"])})


def prepare(root, module, run_id):
    apis = json.loads((root / "docs/analysis/api_map.json").read_text())
    if module not in apis:
        raise ValueError("module is not in the pinned API map")
    order = json.loads((root / "docs/analysis/port_order.json").read_text())
    unit = next(u for u in order if module in u["modules"])
    if unit["cycle"]:
        raise ValueError("multi-module cycle units require a later task type")
    entries = apis[module]["entries"]
    functions = [e["name"] for e in entries if e["kind"] == "function"]
    if not functions:
        raise ValueError("module has no declared pure-function domains")
    tests = generate_tests(module, functions)  # Fail before creating worktrees on unsupported domains.
    worktree, base = Git(root).create_task(run_id)
    symbol = module.replace(".", "_")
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
    dump(bundle / "api.json", apis[module])
    dump(bundle / "task.json", task.metadata())
    update_registration(worktree, task)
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
