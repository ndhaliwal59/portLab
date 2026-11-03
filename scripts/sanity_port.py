"""Archive and replace only the handwritten sanity function, idempotently."""
import ast
from pathlib import Path
import shutil

ROOT = Path(__file__).resolve().parents[1]


def main():
    source = ROOT / "upstream/netaddr/strategy/__init__.py"
    target = ROOT / "work/netaddr/strategy/__init__.py"
    archive = ROOT / "work/netaddr/_orig/strategy/__init__.py"
    archive.parent.mkdir(parents=True, exist_ok=True)
    (archive.parent.parent / "__init__.py").touch()
    shutil.copyfile(source, archive)
    tree = ast.parse(source.read_text())
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "int_to_words")
    lines = source.read_text().splitlines(keepends=True)
    lines[node.lineno - 1:node.end_lineno] = ["# Function-level sanity port; remaining module behavior stays Python.\n",
                                           "from netaddr._netaddr_rs import int_to_words\n"]
    target.write_text("".join(lines))
    from harness.domains import generate_tests
    (ROOT / "tests/differential/test_sanity_generated.py").write_text(generate_tests("netaddr.strategy", ["int_to_words"]))


if __name__ == "__main__":
    import sys
    import os
    if Path(sys.prefix).resolve() != (ROOT / ".venv").resolve():
        os.execv(str(ROOT / ".venv/bin/python"), [str(ROOT / ".venv/bin/python"), __file__])
    sys.path.insert(0, str(ROOT))
    main()
