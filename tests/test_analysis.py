import ast
import json
from harness.analysis.graph import imports, port_order
from harness.analysis.apimap import api
from harness.analysis.stubs import rust_stub


def test_relative_import_and_alias(tmp_path):
    path = tmp_path / "child.py"
    path.write_text("from . import sibling as alias\nfrom ..core import Error\n")
    assert imports("pkg.sub.child", path, {"pkg.sub.sibling", "pkg.core"}) == ["pkg.core", "pkg.sub.sibling"]


def test_cycles_and_dependency_order():
    graph = {"a": ["b"], "b": ["c"], "c": ["b"], "d": []}
    units = port_order(graph)
    assert units[0]["modules"] == ["b", "c"]
    assert units[0]["cycle"]
    assert next(i for i, u in enumerate(units) if "a" in u["modules"]) > 0


def test_api_defaults_raises_classes_reexports(tmp_path):
    source = tmp_path / "module.py"
    source.write_text("from .other import Thing\nFLAG=3\ndef f(a,/,b=2,*,c=None):\n raise ValueError('x')\nclass C:\n def __init__(self,x): pass\n")
    entries = api(source)
    func = next(e for e in entries if e["name"] == "f")
    assert "/" in func["signature"] and "c=None" in func["signature"]
    assert func["raises"] == ["ValueError('x')"]
    assert {e["kind"] for e in entries} == {"constant", "reexport", "function", "class"}
    assert 'PyNotImplementedError' in rust_stub(entries)
