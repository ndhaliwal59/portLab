import json

import pytest

from harness.discovery import build_plan, inspect_source
from harness.project_benchmark import monitor_discovery_call
from harness.project_analysis import parse_discovery_py_spy_raw












@pytest.mark.parametrize("source, shape, hazards, qualname", [
    ("def f(x):\n    for i in range(x):\n        eval(str(i))\n    return getattr(x, 'name')\n",
     "numeric-loop", ["dynamic-attribute", "eval"], None),
    ("def f(text):\n    return text.strip().split(',')\n", "string-dict", [], None),
    ("def f(callback, values):\n    return [callback(value) for value in values]\n",
     "object-heavy", ["callback"], None),
    ("def double(pt):\n"
     "    x, y, z = pt\n"
     "    a = (x*x)\n"
     "    b = (y*y)\n"
     "    c = (2*z*z) % q\n"
     "    return ((a+b) % q, (a-b) % q, c, (a*b) % q)\n",
     "numeric-arithmetic", [], "double"),
    ("def scale(pt, n):\n"
     "    if n == 0:\n"
     "        return pt\n"
     "    doubled = scale(pt, n >> 1)\n"
     "    return doubled if n & 1 else doubled\n",
     "numeric-loop", [], "scale"),
    ("def add(a, b):\n    return a + b\n", "unclassified", [], "add"),
    ("def first(items):\n    return items[0]\n", "unclassified", [], "first"),
    ("def match_core(self, text, pos, cache, error):\n"
     "    expr_cache = cache[id(self)]\n"
     "    if pos in expr_cache:\n"
     "        return expr_cache[pos]\n"
     "    expr_cache[pos] = None\n"
     "    node = expr_cache[pos]\n"
     "    if getattr(error, 'expr', None) is None:\n"
     "        raise RuntimeError(pos)\n"
     "    return node\n",
     "string-dict", ["control-exception", "dynamic-attribute"], "match_core"),
])
def test_source_shape_and_hazards_are_bounded(tmp_path, source, shape, hazards, qualname):
    path = tmp_path / "source.py"
    path.write_text(source)
    result = inspect_source(path, qualname)
    assert result["shape"] == shape
    assert result["hazards"] == hazards


def test_source_inspection_resolves_nested_function_span_and_encoding(tmp_path):
    path = tmp_path / "source.py"
    path.write_bytes(b"# coding: latin-1\ndef outer():\n    eval('caf\xe9')\n"
                     b"    def inner(values):\n        return [int(value) for value in values]\n")
    result = inspect_source(path, "outer.<locals>.inner")
    assert result["shape"] == "numeric-loop"
    assert result["hazards"] == []
    assert (result["line"], result["end_line"]) == (4, 5)




def test_property_getter_and_setter_keep_distinct_source_identities(tmp_path):
    source = tmp_path / "pkg/mod.py"
    source.parent.mkdir(parents=True)
    source.write_text('''class Cache:
    @property
    def size(self):
        return self._size
    @size.setter
    def size(self, value):
        if value < 0:
            raise ValueError(value)
        self._size = value
''')
    getter = inspect_source(source, "Cache.size", lineno=3)
    setter = inspect_source(source, "Cache.size", lineno=6)
    assert (getter["line"], getter["end_line"]) == (3, 4)
    assert getter["hazards"] == []
    assert (setter["line"], setter["end_line"]) == (6, 9)
    assert setter["hazards"] == ["control-exception"]
    assert "unresolved-source" in inspect_source(source, "Cache.size", lineno=99)["hazards"]


def test_function_defined_inside_conditional_keeps_its_source_span(tmp_path):
    source = tmp_path / "toc.py"
    source.write_text(
        "def add_toc_hook(heading_id=None):\n"
        "    if heading_id is None:\n"
        "        def heading_id(token, index):\n"
        "            return 'toc_' + str(index + 1)\n"
        "    return heading_id\n")
    result = inspect_source(source, "add_toc_hook.<locals>.heading_id", lineno=3)
    assert "unresolved-source" not in result["hazards"]
    assert (result["line"], result["end_line"]) == (3, 4)


def test_unresolved_source_does_not_abort_the_plan(tmp_path):
    from types import SimpleNamespace
    root = tmp_path / "reference" / "demo"
    root.mkdir(parents=True)
    (root / "parse.py").write_text(
        "def parse(text):\n"
        "    total = 0\n"
        "    for item in text:\n"
        "        total += ord(item)\n"
        "    return total\n")
    spec = SimpleNamespace(root=str(tmp_path), reference="reference", package="demo",
                           import_root=".", adapter={"package": "demo", "modules": ["demo"]}, tests=[])
    profile = {"opportunities": [
        {"file": "demo/parse.py", "qualname": "parse", "function": "parse", "line": 1,
         "workloads": [{"id": "primary", "exclusive_seconds": 2.0}]},
        {"file": "demo/parse.py", "qualname": "missing", "function": "missing", "line": 9,
         "workloads": [{"id": "primary", "exclusive_seconds": 1.0}]},
    ]}
    evidence = {"complete": True, "fingerprint": "abc", "workloads": [
        {"id": "primary", "role": "primary", "weight": 1.0}], "results": [{
            "id": "primary", "role": "primary", "samples_ns": [100_000_000] * 9,
            "discovery_profile": {"complete": True, "py_spy": {"repetitions": []}, "edges": []}}]}
    plan = build_plan(spec, profile, evidence, calibration={"complete": True})
    assert plan["decision_state"] == "actionable"
    tasks = plan["tasks"]
    assert {task["entry_root"] for task in tasks} == {
        "demo/parse.py::parse:1", "demo/parse.py::missing:9"}
    missing = next(task for task in tasks if task["entry_root"].endswith("::missing:9"))
    assert "unresolved-source" in missing["hazards"]
    assert missing["source_references"] == [
        {"file": "demo/parse.py", "qualname": "missing", "line": 9, "end_line": None}]
    assert any("could not be resolved" in item for item in missing["evidence_limitations"])
    resolved = next(task for task in tasks if "::parse:" in task["entry_root"])
    assert resolved["source_references"][0]["end_line"] == 5










def test_monitoring_records_only_bounded_shapes_and_edges(tmp_path):
    path = tmp_path / "monitored.py"
    path.write_text("def child(values):\n    return len(values)\ndef caller(values):\n    return child(values)\n")
    import importlib.util
    import sys
    spec = importlib.util.spec_from_file_location("monitored", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["monitored"] = module
    spec.loader.exec_module(module)
    result, evidence = monitor_discovery_call(lambda: module.caller([1, 2, 3]), tmp_path)
    assert result == 3
    if sys.version_info >= (3, 12):
        assert evidence["complete"] is True
        assert any(edge["callee"].endswith("child:1") for edge in evidence["edges"])
        assert evidence["arguments"]["monitored.py::caller:3"]["values"] == {
            "type": "builtins.list", "size": "1-8", "items": ["builtins.int"]}
        assert '"value":' not in json.dumps(evidence)
    else:
        assert evidence["complete"] is False






def test_py_spy_evidence_excludes_startup_and_separates_native_time():
    raw = (b"startup.py:import 999\n"
           b"bench.py:discovery_timed_region;loop (library.py:3) 800\n"
           b"bench.py:discovery_timed_region;loop (library.py:3);native (module.so) 250\n")
    assert parse_discovery_py_spy_raw(raw) == {"python_samples": 800, "native_samples": 250,
        "unclassified_samples": 0, "sample_count": 1050,
        "python_function_samples": {"library.py::loop:3": 800}}


def test_py_spy_uses_executing_leaf_with_libc_and_native_callers():
    prefix = b"0x123 (libc.so.6);discovery_timed_region (bench.py:4);"
    raw = (prefix + b"join (python3.12);loop (library.py:3) 239\n" +
           prefix + b"loop (library.py:3);_sre_SRE_Pattern_match (python3.12) 30\n" +
           prefix + b"loop (library.py:3);native (module.so) 4\n" +
           prefix + b"unknown 2\n")
    assert parse_discovery_py_spy_raw(raw) == {
        "python_samples": 239, "native_samples": 34, "unclassified_samples": 2,
        "sample_count": 275, "python_function_samples": {"library.py::loop:3": 239}}


def test_construct_expression_objects_do_not_break_monitoring(tmp_path):
    import importlib.util
    import sys
    from pathlib import Path
    path = Path(__file__).parent / 'fixtures/construct/expr.py'
    spec = importlib.util.spec_from_file_location('construct_expr_regression', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        result, evidence = monitor_discovery_call(lambda: module.this({'ok': True}), path.parent)
        assert result == {'ok': True}
        assert evidence['complete']
        assert evidence['calls']
    finally:
        sys.modules.pop(spec.name, None)


def test_instrumentation_setup_error_is_not_a_library_exception(monkeypatch, tmp_path):
    import sys
    import pytest
    from harness.project_benchmark import DiscoveryInstrumentationError
    called = []
    def broken(*args):
        raise RuntimeError('collector unavailable')
    monkeypatch.setattr(sys.monitoring, 'get_tool', broken)
    with pytest.raises(DiscoveryInstrumentationError, match='collector unavailable'):
        monitor_discovery_call(lambda: called.append(True), tmp_path)
    assert not called


def test_cumulative_configuration_limits_are_validated(tmp_path):
    from pathlib import Path
    import pytest
    from harness.config import load_config
    default = Path(__file__).parent.parent / 'harness/config.toml'
    path = tmp_path / 'config.toml'
    path.write_text(default.read_text().replace('repair_attempts = 2\n', 'repair_attempts = 5\n'))
    assert load_config(path)['cumulative']['repair_attempts'] == 5
    path.write_text(path.read_text().replace('repair_attempts = 5\n', 'repair_attempts = true\n'))
    with pytest.raises(ValueError, match='invalid cumulative limit'):
        load_config(path)


def test_discovery_never_registers_local_events_on_extension_shims(monkeypatch, tmp_path):
    import sys
    from types import ModuleType
    module = ModuleType('shim_regression')
    module.__file__ = str(tmp_path / 'shim_regression.py')
    exec(compile('class Parser:\n    def parse(self):\n        return 42\n', module.__file__, 'exec'), module.__dict__)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    def reject_shim(*args):
        raise SystemError("cannot instrument shim code object 'zipf'")
    monkeypatch.setattr(sys.monitoring, 'set_local_events', reject_shim)
    result, evidence = monitor_discovery_call(module.Parser().parse, tmp_path)
    assert result == 42 and evidence['complete']
    assert any('Parser.parse' in key for key in evidence['entry_roots'])


def test_callback_errors_escape_library_outcome_capture(monkeypatch, tmp_path):
    import sys
    from types import ModuleType
    import pytest
    from harness import project_benchmark as runner
    module = ModuleType('callback_failure')
    module.__file__ = str(tmp_path / 'callback_failure.py')
    exec(compile('def work(value):\n    return value\n', module.__file__, 'exec'), module.__dict__)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    def broken(value):
        raise RuntimeError('broken observer')
    monkeypatch.setattr(runner, '_bounded_shape', broken)
    with pytest.raises(runner.DiscoveryInstrumentationError, match='broken observer'):
        monitor_discovery_call(lambda: runner.outcome(module.work, [1], {}, []), tmp_path)
