"""Literal public-API calls become the frozen workload manifest."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from harness import project_checks as workflow_checks
from harness.project_workloads import (WorkloadSourceError, derive_discovery_workloads,
                                       derive_workloads, order_screening_candidates)
from harness.projects import freeze_derived_workload, load_project, prepare_project


def _source(tmp_path, tests):
    source = tmp_path / "demo"
    package = source / "demo"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("def value(text):\n    return text\n\ndef parse(text):\n    return text\n")
    test_dir = source / "tests"
    test_dir.mkdir()
    (test_dir / "test_value.py").write_text(tests)
    (source / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "1.2.3"\n')
    return source


def test_screening_keeps_distinct_apis_and_large_inputs():
    workloads = [{"id": f"parse-{size}", "module": "demo", "function": "parse", "args": ["x" * size]}
                 for size in range(12)]
    workloads.append({"id": "format", "module": "demo", "function": "format", "args": ["xx"]})
    ranked = order_screening_candidates(workloads, initial=3, repair=2)
    assert {row["id"] for row in ranked["initial"]} == {"format", "parse-11", "parse-0"}


def test_discovery_reads_documented_calls_and_literal_object_fixtures(tmp_path):
    source = _source(tmp_path, """
from ast import parse
from demo import Wrapper

def test_value():
    node = parse("value = 42")
    wrapper = Wrapper(node)
    assert not wrapper.empty()
""")
    (source / "README.rst").write_text('.. code-block:: python\n\n    import demo\n    demo.parse("42")\n')
    spec = SimpleNamespace(root=source, reference=".", package="demo", tests=["tests/test_value.py"])
    discovered = derive_discovery_workloads(spec)
    workloads = discovered["manifest"]["workloads"]
    assert any(row["function"] == "parse" and row["args"] == ["42"] for row in workloads)
    wrapper = next(row for row in workloads if row["function"] == "Wrapper")
    assert wrapper["scenario"]["setup"][0]["value"] == {"fixture": "ast.parse", "text": "value = 42"}
    assert set(row["source"] for row in discovered["provenance"]) == {"README.rst", "tests/test_value.py"}


def test_derived_workloads_keep_literal_calls_and_skip_exceptions(tmp_path):
    source = _source(tmp_path, """
import demo
import pytest

def test_small():
    demo.value(1)

def test_large():
    text = "select " + "1"
    demo.value(text)

@pytest.mark.parametrize("text", ["select a", "select b"])
def test_param(text):
    demo.parse(text)

def test_invalid():
    with pytest.raises(ValueError):
        demo.value("bad")

def test_dynamic():
    demo.value(open("x"))
""")
    spec = prepare_project(str(source), root=tmp_path / "controller")
    manifest = derive_workloads(spec)
    by_id = {item["id"]: item for item in manifest["workloads"]}
    assert by_id["value-primary-1"]["args"] == ["select 1"]
    assert by_id["value-primary-1"]["role"] == "primary"
    assert by_id["parse-primary-1"]["args"] == ["select a"]
    assert by_id["value-regression-1"] == {**by_id["value-regression-1"], "role": "regression", "args": [1], "case": "boundary"}
    assert all(item["args"] != ["bad"] for item in manifest["workloads"])
    assert all(item["args"] != ["x"] for item in manifest["workloads"])
    again = derive_workloads(spec)
    assert again == manifest


def test_missing_literal_calls_block_workload_discovery(tmp_path):
    source = _source(tmp_path, "import demo\ndef test_dynamic():\n    demo.value(object())\n")
    spec = prepare_project(str(source), root=tmp_path / "controller")
    with pytest.raises(WorkloadSourceError, match="no literal public-API calls") as error:
        derive_workloads(spec)
    assert error.value.blocker["code"] == "workloads-missing"


def test_discovery_skips_unresolved_values_inside_single_parameter(tmp_path):
    source = _source(tmp_path, """
import demo
import pytest

SENTINEL = object()

@pytest.mark.parametrize("pair", [(1, SENTINEL), (2, 3)])
def test_single(pair):
    demo.value(pair)

@pytest.mark.parametrize("value, expected", [(4, SENTINEL)])
def test_multiple(value, expected):
    demo.value(value)
""")
    spec = SimpleNamespace(root=source, reference=".", package="demo", tests=["tests/test_value.py"])
    workloads = derive_discovery_workloads(spec)["manifest"]["workloads"]
    assert [row["args"] for row in workloads] == [[4], [{"$portlab": "tuple", "items": [2, 3]}]]


def test_freeze_derived_workload_updates_the_project_hash(tmp_path):
    source = _source(tmp_path, "import demo\ndef test_value():\n    demo.value('select 1')\n")
    spec = prepare_project(str(source), root=tmp_path / "controller")
    updated = freeze_derived_workload(spec)
    restored = load_project(updated.id, tmp_path / "controller")
    assert restored.workload == updated.workload
    assert restored.workload_hash == updated.workload_hash
    assert restored.configuration_hash == updated.configuration_hash
    saved = Path(restored.root) / restored.workload
    assert saved.is_file()
    assert freeze_derived_workload(restored) == restored


def test_sqlparse_tests_yield_public_parse_calls():
    root = Path(__file__).parents[1] / "pilots" / "sqlparse"
    tests = ["tests/test_parse.py", "tests/test_format.py", "tests/test_split.py"]
    spec = SimpleNamespace(root=str(root), reference="reference", package="sqlparse", tests=tests)
    manifest = derive_workloads(spec)
    primaries = [item for item in manifest["workloads"] if item["role"] == "primary"]
    assert primaries
    assert {item["function"] for item in primaries} <= {"parse", "format", "split"}
    assert all(item["kwargs"].get("keyword_case") != "foo" for item in manifest["workloads"])


def test_discovery_workloads_include_supported_bench_sources_with_provenance(tmp_path):
    source = _source(tmp_path, "import demo\ndef test_value():\n    demo.value('from-test')\n")
    bench = source / "benchmarks"
    bench.mkdir()
    (bench / "bench_value.py").write_text("import demo\ndef run():\n    demo.parse('from-bench')\n")
    spec = prepare_project(str(source), root=tmp_path / "controller")
    discovered = derive_discovery_workloads(spec)
    inputs = {tuple(row["args"]) for row in discovered["manifest"]["workloads"]}
    assert ("from-test",) in inputs
    assert ("from-bench",) in inputs
    assert {row["source_kind"] for row in discovered["provenance"]} >= {"selected-test", "benchmark"}
    assert all(row["importance_weight"] == 1 for row in discovered["provenance"])
    assert derive_discovery_workloads(spec) == discovered


def test_discovery_merges_identical_calls_and_preserves_source_weights(tmp_path):
    source = _source(tmp_path, "import demo\ndef test_value():\n    demo.value('same')\n")
    bench = source / "benchmarks"
    bench.mkdir()
    (bench / "bench_value.py").write_text("import demo\ndef run():\n    demo.value('same')\n")
    spec = prepare_project(str(source), root=tmp_path / "controller")
    discovered = derive_discovery_workloads(spec)
    assert len(discovered["manifest"]["workloads"]) == 1
    provenance = discovered["provenance"][0]
    assert provenance["importance_weight"] == 2
    assert {entry["source_kind"] for entry in provenance["sources"]} == {"selected-test", "benchmark"}
    assert derive_discovery_workloads(spec) == discovered


def test_discovery_workloads_keep_declared_scenarios_and_weight(tmp_path):
    from dataclasses import replace
    import json
    source = _source(tmp_path, "import demo\ndef test_value():\n    demo.value('from-test')\n")
    spec = prepare_project(str(source), root=tmp_path / "controller")
    spec = replace(spec, workload="scenario-workloads.json")
    manifest = {"schema_version": 1, "workloads": [{
        "id": "scenario", "module": "demo", "function": "value", "role": "primary",
        "args": ["scenario"], "kwargs": {}, "native_observation_module": "demo",
        "native_calls_per_call": 1, "native_required": True, "projection": [], "case": "valid",
        "importance_weight": 3, "scenario": {"module": "demo", "setup": "value",
            "run": "value", "observe": "value"}}]}
    (Path(spec.root) / spec.workload).write_text(json.dumps(manifest))
    discovered = derive_discovery_workloads(spec)
    scenario = next(item for item in discovered["manifest"]["workloads"] if item.get("scenario"))
    provenance = next(item for item in discovered["provenance"] if item["id"] == scenario["id"])
    assert provenance["source_kind"] == "declared-scenario"
    assert provenance["importance_weight"] == 3


def test_discovery_does_not_merge_different_scenario_contracts(tmp_path):
    from dataclasses import replace
    import json
    source = _source(tmp_path, "import demo\ndef test_value():\n    demo.value('same')\n")
    spec = replace(prepare_project(str(source), root=tmp_path / "controller"),
                   workload="scenarios.json")
    scenarios = [{"id": name, "module": "demo", "function": "value",
        "args": ["same"], "kwargs": {}, "role": "primary",
        "scenario": {"module": "demo", "setup": "value", "run": "value", "observe": observer}}
        for name, observer in (("one", "value"), ("two", "parse"))]
    (Path(spec.root) / spec.workload).write_text(json.dumps({"schema_version": 1, "workloads": scenarios}))
    manifest = derive_discovery_workloads(spec)["manifest"]
    assert len(manifest["workloads"]) == 3
    assert len([row for row in manifest["workloads"] if row.get("scenario")]) == 2


def test_unittest_error_contexts_and_default_api_aliases(tmp_path):
    source = _source(tmp_path, '''
import unittest
from demo import value
class Tests(unittest.TestCase):
    def test_valid(self, call=value):
        self.assertEqual(call("valid"), "valid")
    def test_invalid(self):
        with self.assertRaisesRegex(TypeError, "bad"):
            value(None)
''')
    spec = prepare_project(str(source), root=tmp_path / "controller")
    manifest = derive_workloads(spec)
    assert any(row["args"] == ["valid"] for row in manifest["workloads"])
    assert all(row["args"] != [None] for row in manifest["workloads"])


def test_discovery_does_not_treat_function_identity_assertions_as_calls():
    import ast
    from harness.project_workloads import _operation_calls
    tree = ast.parse('''
from demo import value
from demo.scripts import script as alias
def test_alias():
    assert value is value
    assert alias.check is value
''')
    assert _operation_calls(tree, "demo", discovery=True) == []


def test_discovery_inlines_one_straight_line_literal_test_helper():
    import ast
    from harness.project_workloads import _operation_calls
    tree = ast.parse('''
from demo import frame_protocol as fp
class Tests:
    def _decode(self, payload, client):
        decoder = fp.FrameDecoder(client=client)
        decoder.receive_bytes(payload)
        frame = decoder.process_buffer()
        assert frame is not None
        assert frame.payload == payload
    def test_frame(self):
        self._decode(b"frame", True)
''')
    rows = _operation_calls(tree, "demo", discovery=True)
    assert len(rows) == 1
    assert (rows[0]["module"], rows[0]["function"]) == ("demo.frame_protocol", "FrameDecoder")
    scenario = rows[0]["scenario"]
    assert any("FrameDecoder" in str(step) for step in scenario["run"])
    assert any("process_buffer" in str(step) for step in scenario["run"])


def test_derived_inputs_preserve_bytes_and_tuple_types(tmp_path):
    from harness.project_benchmark import decode
    source = _source(tmp_path, '''
import demo

def test_inputs():
    data = (b"abc", [1, 2])
    demo.value(data)
''')
    spec = prepare_project(str(source), root=tmp_path / "controller")
    row = derive_workloads(spec)["workloads"][0]
    assert decode(row["args"]) == [(b"abc", [1, 2])]


def _stateful_source(tmp_path):
    source = _source(tmp_path, '''
import unittest
from demo import Buffer
class Tests(unittest.TestCase):
    def test_sequence(self):
        buffer = Buffer[int](2)
        buffer[1] = 10
        buffer[2] = 20
        self.assertEqual(buffer[1], 10)
        buffer.clear()
        buffer[3] = 30
        self.assertEqual(len(buffer), 1)
        self.assertNotIn(1, buffer)
        self.assertEqual(buffer[3], 30)
        with self.assertRaises(KeyError):
            buffer[99]
''')
    (source / "demo/__init__.py").write_text('''
class Buffer:
    @classmethod
    def __class_getitem__(cls, arg):
        assert arg is int
        return cls
    def __init__(self, size):
        self._data = {}
    def __setitem__(self, key, value):
        self._data[key] = value
    def __getitem__(self, key):
        return self._data[key]
    def __contains__(self, key):
        return key in self._data
    def __len__(self):
        return len(self._data)
    def clear(self):
        self._data.clear()
''')
    return source


def test_stateful_program_uses_fresh_setup_and_detects_mutation_regressions(tmp_path):
    import json
    import subprocess
    import sys
    from harness import project_benchmark
    source = _stateful_source(tmp_path)
    spec = prepare_project(str(source), root=tmp_path / "controller")
    manifest = derive_workloads(spec)
    scenario = next(row for row in manifest["workloads"] if row.get("scenario"))
    assert "99" not in json.dumps(scenario["scenario"])
    path = tmp_path / "workloads.json"
    path.write_text(json.dumps({"schema_version": 1, "workloads": [scenario]}))
    def execute(mode):
        completed = subprocess.run([sys.executable, "-I", project_benchmark.__file__,
            "--package-root", str(source), "--workload-file", str(path), "--mode", mode,
            "--minimum-batch-seconds", "0.001", "--reference-baseline"],
            cwd=tmp_path, capture_output=True, text=True, timeout=30)
        assert completed.returncode == 0, completed.stderr
        return json.loads(completed.stdout)["results"][0]
    baseline = execute("smoke")
    assert baseline["result"]["status"] == "return"
    assert [row["value"] for row in baseline["result"]["value"]["value"]] == [10, 1, False, 30]
    assert execute("search")["result"] == baseline["result"]
    # An implementation bug changes the actual observed collection behavior.
    module = source / "demo/__init__.py"
    module.write_text(module.read_text().replace("self._data.clear()", "pass"))
    assert execute("smoke")["result"] != baseline["result"]


def test_bound_method_and_first_loop_value_are_timed_operations():
    import ast
    import json
    from harness.project_workloads import _operation_calls

    tree = ast.parse('''
from demo import Point
class Tests:
    def test_scale(self):
        scale = Point.scale
        result = scale(-5)
        self.assertPointsEqual(result, result)
        for i in range(-50, 10):
            self.assertPointsEqual(scale(i), scale(i))
        with self.assertRaises(ValueError):
            scale("bad")
''')
    found = _operation_calls(tree, "demo")
    encoded = json.dumps(found)
    assert "-5" in encoded
    assert "-50" in encoded
    assert "bad" not in encoded
    runs = [step for item in found for step in item["scenario"]["run"]]
    assert any(step.get("assign") == "result" for step in runs)
    assert any("scale" in json.dumps(step) and "-50" in json.dumps(step) for step in runs)


def test_assigned_receiver_call_executes_in_run_instead_of_setup(monkeypatch):
    import ast
    import sys
    from types import ModuleType
    from harness.project_workloads import _operation_calls
    from harness.project_benchmark import decode
    from harness.workload_operations import compile_operations

    calls = []
    module = ModuleType("demo")

    class Decoder:
        def __init__(self):
            calls.append("setup")

        def decode(self, data):
            calls.append("decode")
            return data.upper()

    module.Decoder = Decoder
    monkeypatch.setitem(sys.modules, "demo", module)
    tree = ast.parse('''
from demo import Decoder
def test_headers():
    decoder = Decoder()
    data = b"headers"
    result = decoder.decode(data)
    assert result == b"HEADERS"
''')
    program = _operation_calls(tree, "demo")[0]["scenario"]
    setup, run, observe = compile_operations(program, "demo", decode)
    state = setup()
    assert calls == ["setup"]
    result = run(state)
    assert calls == ["setup", "decode"]
    assert observe(result, state) == [b"HEADERS"]
    second_state = setup()
    assert calls == ["setup", "decode", "setup"]
    assert run(second_state) == result
    assert calls == ["setup", "decode", "setup", "decode"]


def test_discovery_preserves_allowlisted_operator_callbacks(monkeypatch):
    import ast
    import sys
    from types import ModuleType
    from harness.project_benchmark import decode
    from harness.project_workloads import _operation_calls
    from harness.workload_operations import compile_operations

    module = ModuleType("demo")

    def curry(function):
        def curried(*args):
            if len(args) >= 2:
                return function(*args)
            return lambda *more: function(*args, *more)
        return curried

    module.curry = curry
    monkeypatch.setitem(sys.modules, "demo", module)
    tree = ast.parse('''
from demo import curry
from operator import mul
def test_curry():
    cmul = curry(mul)
    double = cmul(2)
    assert double(10) == 20
''')
    workload = _operation_calls(tree, "demo")[0]
    program = workload["scenario"]
    assert program["run"][0]["value"]["args"][0] == {
        "callback": {"module": "operator", "name": "mul"}}
    setup, run, observe = compile_operations(program, "demo", decode)
    state = setup()
    result = run(state)
    assert observe(result, state) == [20]


def test_operation_contract_rejects_private_external_and_unbounded_programs():
    from copy import deepcopy
    from harness.workload_operations import validate_operations
    program = {"kind": "operations", "setup": [{"assign": "obj", "value": {
        "call": {"api": {"module": "demo", "name": "Buffer"}}, "args": [], "kwargs": {}}}],
        "run": [{"capture": {"builtin": "len", "args": [{"ref": "obj"}]}}]}
    validate_operations(program, "demo")
    invalid_callback = deepcopy(program)
    invalid_callback["run"] = [{"capture": {"callback": {
        "module": "operator", "name": "attrgetter"}}}]
    with pytest.raises(ValueError):
        validate_operations(invalid_callback, "demo")
    for mutation in ("private", "external", "forward", "steps", "shell"):
        invalid = deepcopy(program)
        if mutation == "private":
            invalid["run"] = [{"capture": {"attribute": {"ref": "obj"}, "name": "__class__"}}]
        elif mutation == "external":
            invalid["setup"][0]["value"]["call"]["api"]["module"] = "os"
        elif mutation == "forward":
            invalid["run"][0]["capture"]["args"] = [{"ref": "missing"}]
        elif mutation == "steps":
            invalid["run"] *= 129
        else:
            invalid["run"] = [{"capture": {"builtin": "eval", "args": []}}]
        with pytest.raises(ValueError):
            validate_operations(invalid, "demo")


def test_type_results_use_identity_and_callable_results_need_observers():
    from harness.project_benchmark import outcome, snapshot
    assert snapshot((int, float))["value"] == [
        {"type": "builtins.type", "value": "builtins.int"},
        {"type": "builtins.type", "value": "builtins.float"}]
    result = outcome(lambda: (lambda: 42), [], {}, [])
    assert result["status"] == "observation_error"


def test_screening_skips_bad_calls_and_observers_before_selecting(monkeypatch, tmp_path):
    import json
    from harness import project_analysis
    from harness.project_workloads import derive_workload_candidates, screen_workload_candidates, select_workloads
    source = _source(tmp_path, '''
import demo

def test_calls():
    demo.value("good")
    demo.value("throws")
    demo.value("opaque")
    demo.value("unstable")
''')
    spec = prepare_project(str(source), root=tmp_path / "controller")
    candidates = derive_workload_candidates(spec)
    commands = []
    def probe(_spec, manifest, _tree, **kwargs):
        assert kwargs["samples"] == 2
        assert kwargs["timing_mode"] == "smoke"
        item = manifest["workloads"][0]
        arg = item["args"][0]
        commands.append(arg)
        if arg == "opaque":
            raise ValueError("fixture or observer failed")
        if arg == "unstable":
            raise ValueError("workload result was unstable")
        return {"results": [{"result": {"status": "exception" if arg == "throws" else "return"}}]}
    monkeypatch.setattr(project_analysis, "execute_workloads", probe)
    monkeypatch.setattr(project_analysis, "ProjectProfiler", lambda *args, **kwargs: object())
    evidence = Path(spec.root) / "runs/bundle/workload-selection.json"
    accepted = screen_workload_candidates(spec, candidates, source, evidence_path=evidence)
    assert [row["args"] for row in accepted] == [["good"]]
    frozen = select_workloads(accepted)
    assert all(row["args"] == ["good"] for row in frozen["workloads"])
    assert len(json.loads(evidence.read_text())["candidates"]) == 4
    assert screen_workload_candidates(spec, candidates, source, evidence_path=evidence) == accepted
    assert len(commands) == 4
    (source / "demo/__init__.py").write_text("# changed wheel\n")
    screen_workload_candidates(spec, candidates, source, evidence_path=evidence)
    assert len(commands) == 8


def test_screening_observes_a_regression_case(monkeypatch, tmp_path):
    from harness import project_analysis
    from harness.project_workloads import screen_workload_candidates
    source = _source(tmp_path, 'import demo\ndef test_value():\n    demo.value("kept")\n')
    spec = prepare_project(str(source), root=tmp_path / "controller")
    regression = {"id": "encode-regression-1", "module": "demo", "function": "value",
                  "role": "regression", "args": [42], "kwargs": {}, "case": "boundary",
                  "native_observation_module": "demo", "native_calls_per_call": 1,
                  "native_required": True, "projection": []}
    primary = {**regression, "id": "value-primary-1", "role": "primary", "args": ["kept"],
               "case": "valid"}
    candidates = [{"source": "tests/test_value.py", "workload": primary},
                  {"source": "declared", "workload": regression}]
    seen = []

    def probe(_spec, manifest, _tree, **kwargs):
        assert kwargs["require_primary"] is False
        assert kwargs["samples"] == 2
        seen.append(manifest["workloads"][0]["role"])
        return {"results": [{"result": {"status": "return"}}]}

    monkeypatch.setattr(project_analysis, "execute_workloads", probe)
    monkeypatch.setattr(project_analysis, "ProjectProfiler", lambda *args, **kwargs: object())
    evidence = Path(spec.root) / "runs/bundle/discovery-workload-selection.json"
    accepted = screen_workload_candidates(spec, candidates, source, evidence_path=evidence)
    assert seen == ["primary", "regression"]
    assert [row["workload"]["role"] for row in accepted] == ["primary", "regression"]
    assert not evidence.with_name("workload-probe-input.json").exists()


def test_screening_blocks_without_valid_calls_and_preserves_infrastructure_failures(monkeypatch, tmp_path):
    from harness import project_analysis
    from harness.project_workloads import derive_workload_candidates, screen_workload_candidates
    source = _source(tmp_path, 'import demo\ndef test_invalid():\n    demo.value(None)\n')
    spec = prepare_project(str(source), root=tmp_path / "controller")
    candidates = derive_workload_candidates(spec)
    evidence = Path(spec.root) / "runs/bundle/workload-selection.json"
    monkeypatch.setattr(project_analysis, "ProjectProfiler", lambda *args, **kwargs: object())
    monkeypatch.setattr(project_analysis, "execute_workloads", lambda *args, **kwargs:
                        {"results": [{"result": {"status": "exception"}}]})
    with pytest.raises(WorkloadSourceError, match="no successful"):
        screen_workload_candidates(spec, candidates, source, evidence_path=evidence)
    assert evidence.is_file()
    monkeypatch.setattr(project_analysis, "execute_workloads", lambda *args, **kwargs:
                        (_ for _ in ()).throw(RuntimeError("sandbox unavailable")))
    with pytest.raises(RuntimeError, match="sandbox unavailable"):
        screen_workload_candidates(spec, candidates, source, evidence_path=evidence)


def test_screening_records_timeout_and_continues_to_later_discovery_cases(monkeypatch, tmp_path):
    import json
    import subprocess
    from harness import project_analysis
    from harness.project_workloads import screen_workload_candidates
    source = _source(tmp_path, 'import demo\ndef test_value():\n    demo.value("one")\n')
    spec = prepare_project(str(source), root=tmp_path / "controller")
    candidates = [
        {"source": "tests/test_value.py", "workload": {"id": "first", "module": "demo",
            "function": "value", "role": "primary", "args": [1], "kwargs": {}, "case": "valid"}},
        {"source": "tests/test_value.py", "workload": {"id": "second", "module": "demo",
            "function": "value", "role": "primary", "args": [2], "kwargs": {}, "case": "valid"}},
    ]
    observed = []

    def probe(_spec, manifest, *_args, **_kwargs):
        item = manifest["workloads"][0]
        observed.append(item["id"])
        if item["id"] == "first":
            raise subprocess.TimeoutExpired("python", 30)
        return {"results": [{"result": {"status": "return"}}]}

    monkeypatch.setattr(project_analysis, "execute_workloads", probe)
    monkeypatch.setattr(project_analysis, "ProjectProfiler", lambda *args, **kwargs: object())
    evidence = Path(spec.root) / "runs/bundle/workload-selection.json"
    accepted = screen_workload_candidates(spec, candidates, source, evidence_path=evidence)
    assert observed == ["first", "second"]
    assert [row["workload"]["id"] for row in accepted] == ["second"]
    recorded = json.loads(evidence.read_text())
    assert recorded["complete"] is True
    assert recorded["candidates"][0]["reason"].startswith("TimeoutExpired:")


def test_automatic_workloads_support_single_modules_and_multiple_packages(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    for name in ("alpha", "beta"):
        (source / name).mkdir()
        (source / name / "__init__.py").write_text("def parse(text): return text\n")
    (source / "pyproject.toml").write_text(
        '[project]\nname="multi"\nversion="1"\n[tool.setuptools]\npackages=["alpha", "beta"]\n')
    (source / "tests").mkdir()
    (source / "tests/test_parse.py").write_text(
        'import alpha, beta\ndef test_parse():\n    alpha.parse("one")\n    beta.parse("two")\n')
    spec = prepare_project(str(source), root=tmp_path / "controller")
    rows = derive_workloads(spec)["workloads"]
    assert {row["module"] for row in rows} == {"alpha", "beta"}
    standalone = tmp_path / "single"
    standalone.mkdir()
    (standalone / "alpha.py").write_text("def parse(text): return text\n")
    (standalone / "test_parse.py").write_text('import alpha\ndef test_parse():\n    alpha.parse("one")\n')
    single = SimpleNamespace(root=str(tmp_path), reference="single", tests=["test_parse.py"],
                             package=None, adapter={"module_name": "alpha", "modules": ["alpha"]})
    assert {row["module"] for row in derive_workloads(single)["workloads"]} == {"alpha"}


def test_native_call_proof_excludes_stateful_setup(tmp_path, monkeypatch):
    import json
    import sys
    from types import ModuleType
    from harness import project_benchmark
    module = ModuleType('setup_native_fixture')
    counter = [0]
    def setup():
        counter[0] += 1
        return {}
    module.setup = setup
    module.run = lambda state: 7
    module.observe = lambda result, state: result
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(project_benchmark, 'native_call_count', lambda: counter[0])
    monkeypatch.delenv('PORTLAB_NATIVE_EXTENSION_IMPORT_NAME', raising=False)
    path = tmp_path / 'setup-native.json'
    path.write_text(json.dumps({'schema_version': 1, 'workloads': [{
        'id': 'one', 'module': module.__name__, 'function': 'run', 'role': 'primary',
        'scenario': {'module': module.__name__, 'setup': 'setup', 'run': 'run', 'observe': 'observe'}}]}))
    row = project_benchmark.run_manifest(path, mode='search', minimum_batch_seconds=.001)['results'][0]
    assert row['result']['status'] == 'return'
    assert counter[0] > 0
    assert row['native_timed_calls']['delta'] == 0


@pytest.mark.parametrize("printing", ["direct", "generator", "setup", "run", "observe", "stderr", None])
def test_smoke_rejects_unobserved_console_effects_before_timing(tmp_path, monkeypatch, capsys, printing):
    import json
    import sys
    from types import ModuleType
    from harness.project_benchmark import run_manifest

    module = ModuleType("console_workload_fixture")

    def emit():
        print("x" * 10000, file=sys.stderr if printing == "stderr" else sys.stdout)

    def direct():
        if printing in {"direct", "stderr"}:
            emit()
        return 42

    def generator():
        emit()
        yield 42

    def setup():
        if printing == "setup":
            emit()
        return {}

    def run(state):
        if printing == "run":
            emit()
        return 42

    def observe(value, state):
        if printing == "observe":
            emit()
        return value

    module.direct, module.generator = direct, generator
    module.setup, module.run, module.observe = setup, run, observe
    monkeypatch.setitem(sys.modules, module.__name__, module)
    item = {"id": "one", "module": module.__name__, "function": "generator" if printing == "generator" else "direct",
            "role": "primary", "consume_result": printing == "generator"}
    if printing in {"setup", "run", "observe"}:
        item["scenario"] = {"module": module.__name__, "setup": "setup", "run": "run", "observe": "observe"}
    path = tmp_path / "console.json"
    path.write_text(json.dumps({"schema_version": 1, "workloads": [item]}))
    row = run_manifest(path, mode="smoke")["results"][0]
    if printing:
        assert row["result"]["status"] == "observation_error"
        assert row["result"]["observation_code"] == "console-output-unobserved"
    else:
        assert row["result"] == {"status": "return", "value": {"type": "builtins.int", "value": 42}}
    assert row["timing_api_invocations"] == 0
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_sampler_recreates_state_between_operation_invocations(tmp_path, monkeypatch):
    import itertools
    import json
    import sys
    from types import ModuleType
    from harness import project_benchmark
    module = ModuleType('sample_state_fixture')
    states = []
    def setup():
        state = {'calls': 0}
        states.append(state)
        return state
    def run(state):
        state['calls'] += 1
        return state['calls']
    module.setup, module.run = setup, run
    module.observe = lambda result, state: result
    monkeypatch.setitem(sys.modules, module.__name__, module)
    clock = itertools.count(step=.05)
    monkeypatch.setattr(project_benchmark.time, 'perf_counter', lambda: next(clock))
    path = tmp_path / 'sample-state.json'
    path.write_text(json.dumps({'schema_version': 1, 'workloads': [{
        'id': 'one', 'module': module.__name__, 'function': 'run', 'role': 'primary',
        'scenario': {'module': module.__name__, 'setup': 'setup', 'run': 'run', 'observe': 'observe'}}]}))
    project_benchmark.run_discovery_sample(path, seconds=.5)
    assert len(states) > 1
    assert any(state['calls'] == 1 for state in states)
    assert all(state['calls'] <= 1 for state in states)


def _resolved_suite(tmp_path, functions):
    from types import SimpleNamespace
    body = "".join(f"def {name}(text):\n    return text\n" for name in functions)
    root = tmp_path / "reference"
    source = root / "demo" / "core.py"
    source.parent.mkdir(parents=True)
    source.write_text(body)
    lines = {}
    for number, line in enumerate(body.splitlines(), 1):
        if line.startswith("def "):
            lines[line.split("(")[0][4:]] = number
    spec = SimpleNamespace(root=str(tmp_path), reference="reference", package="demo", import_root=".",
                           adapter={"package": "demo", "modules": ["demo"]},
                           tests=["tests/test_demo.py"],
                           contract={"tests": {"roots": ["tests"], "files": [], "support_paths": []}})
    return spec, root, lines


def _profiled_workload(name, line, seconds):
    from harness.project_workloads import _workload
    workload = _workload({"module": "demo", "function": name, "args": [], "kwargs": {}},
                         "primary", 1, "valid")
    hotspot = {"path": "demo/core.py", "function": name, "line": line, "self_seconds": seconds}
    return workload, {"id": workload["id"], "profile": {"hotspots": [hotspot]}}


def test_profiled_selection_greedily_reaches_suite_time(tmp_path):
    from harness.project_workloads import _workload, select_profiled_mix
    spec, root, lines = _resolved_suite(tmp_path, ("a", "b", "c"))
    base = _workload({"module": "demo", "function": "unused", "args": [], "kwargs": {}},
                     "primary", 1, "valid")
    rows = []
    evidence_rows = []
    suite = []
    for name, suite_seconds in (("a", 50), ("b", 30), ("c", 20)):
        workload, evidence = _profiled_workload(name, lines[name], 1)
        rows.append(workload)
        evidence_rows.append(evidence)
        suite.append({"path": "demo/core.py", "function": name, "line": lines[name],
                      "self_seconds": suite_seconds})
    selected, report = select_profiled_mix(
        {"schema_version": 1, "workloads": [base]},
        {"schema_version": 1, "workloads": rows}, {"results": evidence_rows},
        suite_profile={"hotspots": suite}, spec=spec, reference_root=root)
    assert [row["function"] for row in selected["workloads"] if row["role"] == "primary"] == ["a", "b", "c"]
    assert report["suite_cpu_reachability"] == 1
    assert report["automatic_mix_complete"] is True
    assert report["selected_primary_count"] <= 8
    assert report["selected_regression_count"] <= 4


def test_profiled_selection_breaks_ties_by_discovery_coverage_then_identity(tmp_path):
    from harness.project_workloads import _workload, select_profiled_mix
    spec, root, lines = _resolved_suite(tmp_path, ("alpha", "beta", "zeta"))
    base = _workload({"module": "demo", "function": "unused", "args": [], "kwargs": {}},
                     "primary", 1, "valid")
    rows, evidence_rows, suite = [], [], []
    for name, discovery_seconds in (("zeta", 1), ("alpha", 1), ("beta", 5)):
        workload, evidence = _profiled_workload(name, lines[name], discovery_seconds)
        rows.append(workload)
        evidence_rows.append(evidence)
        suite.append({"path": "demo/core.py", "function": name, "line": lines[name],
                      "self_seconds": 5})
    selected, _report = select_profiled_mix(
        {"schema_version": 1, "workloads": [base]},
        {"schema_version": 1, "workloads": rows}, {"results": evidence_rows},
        suite_profile={"hotspots": suite}, spec=spec, reference_root=root, target_reachability=1)
    assert [row["function"] for row in selected["workloads"] if row["role"] == "primary"][:2] == ["beta", "alpha"]


def test_formatting_only_mix_fails_suite_reachability_with_full_internal_coverage(tmp_path):
    from harness.project_workloads import select_profiled_mix, _workload
    spec, root, lines = _resolved_suite(tmp_path, ("format_text", "match_core"))
    base = _workload({"module": "demo", "function": "unused", "args": [], "kwargs": {}},
                     "primary", 1, "valid")
    workload, evidence = _profiled_workload("format_text", lines["format_text"], 10)
    suite = [
        {"path": "demo/core.py", "function": "format_text", "line": lines["format_text"], "self_seconds": 10},
        {"path": "demo/core.py", "function": "match_core", "line": lines["match_core"], "self_seconds": 90},
    ]
    _selected, report = select_profiled_mix(
        {"schema_version": 1, "workloads": [base]},
        {"schema_version": 1, "workloads": [workload]}, {"results": [evidence]},
        suite_profile={"hotspots": suite}, spec=spec, reference_root=root,
        screening={"rejection_summary": {"observation_error": 2}})
    assert report["discovery_workload_coverage"] == 1
    assert report["suite_cpu_reachability"] < 0.90
    assert report["function_reachability"] == report["suite_cpu_reachability"]
    assert report["automatic_mix_complete"] is True
    assert report["blocker_code"] is None
    assert any(row["qualname"] == "match_core" for row in report["uncovered_hotspots"])
    assert report["rejection_summary"] == {"observation_error": 2}
    missing, missing_report = select_profiled_mix(
        {"schema_version": 1, "workloads": [base]},
        {"schema_version": 1, "workloads": [workload]}, {"results": [evidence]},
        suite_profile=None, spec=spec, reference_root=root)
    assert missing_report["blocker_code"] == "suite-evidence-unusable"
    assert missing_report["automatic_mix_complete"] is False


@pytest.mark.parametrize('successful', [False, True])
def test_locked_intake_freezes_only_after_reference_screening(tmp_path, monkeypatch, successful):
    from dataclasses import replace
    import json
    from harness import project_workflow, project_workloads
    source = _source(tmp_path, 'import demo\ndef test_calls():\n    demo.value("good")\n    demo.value("bad")\n')
    spec = replace(prepare_project(str(source), root=tmp_path / 'controller'),
                   environment_lock={'sha256': 'fixture-lock'})
    metadata_before = (Path(spec.root) / 'project.json').read_bytes()
    order = []
    def baseline(actual, config):
        assert actual is spec
        order.append('baseline')
        return {}, tmp_path / 'installed', {}
    def screen(actual, candidates, site, *, evidence_path):
        assert actual is spec and site == tmp_path / 'installed'
        order.append('screen')
        if not successful:
            raise WorkloadSourceError('no successful reference calls')
        return [row for row in candidates if row['args'] == ['good']]
    monkeypatch.setattr(workflow_checks, '_reference_baseline_for_attribution', baseline)
    monkeypatch.setattr(project_workloads, 'screen_workload_candidates', screen)
    if successful:
        updated = freeze_derived_workload(spec)
        manifest = json.loads((Path(spec.root) / updated.workload).read_text())
        assert all(row['args'] == ['good'] for row in manifest['workloads'])
        assert updated.configuration_hash != spec.configuration_hash
    else:
        with pytest.raises(WorkloadSourceError, match='no successful'):
            freeze_derived_workload(spec)
        assert (Path(spec.root) / 'project.json').read_bytes() == metadata_before
        assert not list((Path(spec.root) / 'runs/controller/workloads').glob('*.json'))
    assert order == ['baseline', 'screen']


def test_snapshot_reads_slots_without_calling_properties_or_hiding_failures(monkeypatch):
    from harness.project_benchmark import (MAX_OBSERVATION_BYTES, MAX_OBSERVATION_DEPTH,
                                           MAX_OBSERVATION_VISITS, ObservationFailure, outcome, snapshot)

    assert (MAX_OBSERVATION_DEPTH, MAX_OBSERVATION_VISITS, MAX_OBSERVATION_BYTES) == (64, 100_000, 16 * 1024 * 1024)

    class Parent:
        __slots__ = ("left",)
        def __init__(self, left):
            self.left = left

    class Child(Parent):
        __slots__ = ("right",)
        def __init__(self, left, right):
            super().__init__(left)
            self.right = right

    class Mixed:
        __slots__ = ("slot_value", "__dict__")
        def __init__(self):
            self.slot_value = 1
            self.dict_value = 2

    class Slotted:
        __slots__ = ("value", "__dict__")
        def __init__(self, value):
            self.value = value

    from collections.abc import Sequence

    class PrivateSequence(Sequence):
        __slots__ = ("_values",)
        def __init__(self, values):
            self._values = values
        def __len__(self):
            return len(self._values)
        def __getitem__(self, index):
            return self._values[index]

    calls = []

    class Measured:
        __slots__ = ("value",)
        def __init__(self, value):
            self.value = value

        @property
        def secret(self):
            calls.append("secret")
            raise AssertionError("property ran")

    nested = Child(Parent("leaf"), "side")
    encoded = snapshot(nested)
    assert encoded["type"].endswith("Child")
    assert encoded["value"]["left"]["value"]["left"]["value"] == "leaf"
    assert encoded["value"]["right"]["value"] == "side"
    mixed = snapshot(Mixed())
    assert list(mixed["value"]) == ["dict_value", "slot_value"]
    assert snapshot(Slotted(3))["value"]["value"]["value"] == 3
    assert Slotted(3).__dict__ == {}
    assert snapshot(PrivateSequence([(b"host", b"localhost")]))["value"][0]["value"] == [
        {"type": "builtins.bytes", "value": "aG9zdA=="},
        {"type": "builtins.bytes", "value": "bG9jYWxob3N0"},
    ]
    shared = Parent("shared")
    assert snapshot([Child(shared, "a"), Child(shared, "b")])["value"][0]["value"]["left"] == (
        snapshot([Child(shared, "a"), Child(shared, "b")])["value"][1]["value"]["left"])
    assert snapshot(Measured(4))["value"]["value"]["value"] == 4
    assert calls == []
    cycle = Parent(None)
    cycle.left = cycle
    encoded_cycle = outcome(lambda: cycle, [], {}, [])
    assert encoded_cycle["status"] == "return"
    assert encoded_cycle["value"]["value"]["left"] == {
        "type": "portlab.reference", "value": encoded_cycle["value"]["id"]}

    class Box:
        def __init__(self):
            self.payload = {1}

    unsupported = outcome(Box, [], {}, [])
    assert unsupported["observation_code"] == "unsupported_value"
    monkeypatch.setattr("harness.project_benchmark.MAX_OBSERVATION_DEPTH", 3)
    deep = []
    cursor = deep
    for _ in range(4):
        child = []
        cursor.append(child)
        cursor = child
    with pytest.raises(ObservationFailure) as depth_error:
        snapshot(deep)
    assert depth_error.value.observation_code == "depth_limit"
    monkeypatch.setattr("harness.project_benchmark.MAX_OBSERVATION_VISITS", 3)
    with pytest.raises(ObservationFailure) as visit_error:
        snapshot([1, 2, 3])
    assert visit_error.value.observation_code == "visit_limit"
    monkeypatch.setattr("harness.project_benchmark.MAX_OBSERVATION_BYTES", 32)
    with pytest.raises(ObservationFailure) as size_error:
        snapshot("x" * 80)
    assert size_error.value.observation_code == "size_limit"


def test_cyclic_workload_results_keep_a_stable_graph_encoding():
    from harness.project_benchmark import outcome, snapshot

    class Node:
        def __init__(self, label):
            self.label = label
            self.child = None

    class Token:
        __slots__ = ("parent", "value")

        def __init__(self, value):
            self.value = value
            self.parent = None

    class Group(Token):
        __slots__ = ("tokens",)

        def __init__(self, parts):
            super().__init__("".join(parts))
            self.tokens = [Token(part) for part in parts]
            for token in self.tokens:
                token.parent = self

    def self_cycle(label):
        node = Node(label)
        node.child = node
        return node

    def shared_cycle():
        node = self_cycle("shared")
        return [node, node]

    def distinct_cycles():
        return [self_cycle("shared"), self_cycle("shared")]

    def mutual_cycle():
        left, right = Node("left"), Node("right")
        left.child = right
        right.child = left
        return left

    acyclic = [{"k": 1}, ("a", None)]
    assert snapshot(acyclic) == {
        "type": "builtins.list",
        "value": [
            {"type": "builtins.dict", "value": [
                [{"type": "builtins.str", "value": "k"}, {"type": "builtins.int", "value": 1}]]},
            {"type": "builtins.tuple", "value": [
                {"type": "builtins.str", "value": "a"},
                {"type": "builtins.NoneType", "value": None}]}]}
    assert "id" not in snapshot(acyclic)
    assert snapshot(acyclic) == snapshot(acyclic)

    loop = outcome(lambda: self_cycle("loop"), [], {}, [])
    assert loop["status"] == "return"
    assert loop == outcome(lambda: self_cycle("loop"), [], {}, [])
    assert loop["value"]["value"]["child"] == {"type": "portlab.reference", "value": loop["value"]["id"]}
    assert loop["value"]["value"]["label"]["value"] == "loop"
    changed = outcome(lambda: self_cycle("other"), [], {}, [])
    assert changed["status"] == "return"
    assert changed["value"] != loop["value"]

    shared = outcome(shared_cycle, [], {}, [])
    distinct = outcome(distinct_cycles, [], {}, [])
    assert shared["status"] == distinct["status"] == "return"
    assert shared == outcome(shared_cycle, [], {}, [])
    assert distinct == outcome(distinct_cycles, [], {}, [])
    assert shared["value"] != distinct["value"]
    assert shared["value"]["value"][1] == {
        "type": "portlab.reference", "value": shared["value"]["value"][0]["id"]}
    assert distinct["value"]["value"][1]["id"] != distinct["value"]["value"][0]["id"]

    mutual = outcome(mutual_cycle, [], {}, [])
    assert mutual["status"] == "return"
    assert mutual == outcome(mutual_cycle, [], {}, [])
    assert mutual["value"] != loop["value"]
    assert mutual["value"]["value"]["child"]["value"]["child"]["type"] == "portlab.reference"

    def grouped(text):
        return Group(text.split())

    same = outcome(lambda: grouped("select 1"), [], {}, [])
    assert same["status"] == "return"
    assert same == outcome(lambda: grouped("select 1"), [], {}, [])
    parent_id = same["value"]["id"]
    assert same["value"]["value"]["tokens"]["value"][0]["value"]["parent"] == {
        "type": "portlab.reference", "value": parent_id}
    assert same["value"]["value"]["tokens"]["value"][0]["value"]["value"]["value"] == "select"
    different = outcome(lambda: grouped("select 2"), [], {}, [])
    assert different["status"] == "return"
    assert different["value"] != same["value"]
    projected = outcome(lambda: grouped("select 1"), [], {}, [{"attribute": "value"}])
    assert projected == {"status": "return", "value": {"type": "builtins.str", "value": "select1"}}


def test_slot_backed_parse_result_survives_screening(monkeypatch, tmp_path):
    import importlib.util
    import json
    from harness.project_benchmark import outcome
    from harness.project_workloads import screen_workload_candidates
    package = tmp_path / "library" / "parsimonious"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    source = package / "grammar.py"
    source.write_text(
        "class Node:\n"
        "    __slots__ = ('expr_name', 'full_text', 'start', 'end', 'children')\n"
        "    def __init__(self, expr_name, full_text, start, end, children=()):\n"
        "        self.expr_name = expr_name\n"
        "        self.full_text = full_text\n"
        "        self.start = start\n"
        "        self.end = end\n"
        "        self.children = children\n"
        "class Grammar:\n"
        "    def parse(self, text):\n"
        "        return self.match(text)\n"
        "    def match(self, text):\n"
        "        return self.match_core(text, 0)\n"
        "    def match_core(self, text, pos):\n"
        "        return self._uncached_match(text, pos)\n"
        "    def _uncached_match(self, text, pos):\n"
        "        return Node('literal', text, pos, pos + len(text), ())\n")
    spec_loader = importlib.util.spec_from_file_location("parsimonious.grammar", source)
    module = importlib.util.module_from_spec(spec_loader)
    spec_loader.loader.exec_module(module)
    observed = outcome(lambda: module.Grammar().parse("ab"), [], {}, [])
    assert observed["status"] == "return"
    fields = observed["value"]["value"]
    assert fields["expr_name"]["value"] == "literal"
    assert fields["full_text"]["value"] == "ab"
    assert fields["start"]["value"] == 0
    assert fields["end"]["value"] == 2
    workload = {"id": "parse-primary-1", "module": "parsimonious.grammar", "function": "parse",
                "role": "primary", "args": ["ab"], "kwargs": {}, "case": "valid",
                "native_observation_module": "parsimonious.grammar", "native_calls_per_call": 1,
                "native_required": True, "projection": []}
    spec = SimpleNamespace(source_hash="source", environment_lock={"sha256": "lock"}, root=str(tmp_path))

    def probe(_spec, _manifest, _tree, **kwargs):
        assert kwargs["samples"] == 2
        return {"results": [{"result": observed}]}

    monkeypatch.setattr("harness.project_analysis.execute_workloads", probe)
    monkeypatch.setattr("harness.project_analysis.ProjectProfiler", lambda *args, **kwargs: object())
    evidence = tmp_path / "workload-selection.json"
    accepted = screen_workload_candidates(
        spec, [{"source": "parsimonious/tests/test_grammar.py", "workload": workload}],
        tmp_path, evidence_path=evidence)
    record = json.loads(evidence.read_text())
    assert [row["workload"]["function"] for row in accepted] == ["parse"]
    assert record["schema_version"] == 2
    assert record["candidates"][0]["source"] == "parsimonious/tests/test_grammar.py"
    assert record["candidates"][0]["rejection_category"] is None
