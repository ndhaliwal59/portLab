"""Literal public-API calls become the frozen workload manifest."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness.project_workloads import (WorkloadSourceError, derive_discovery_workloads,
                                       derive_workloads)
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


def test_operation_contract_rejects_private_external_and_unbounded_programs():
    from copy import deepcopy
    from harness.workload_operations import validate_operations
    program = {"kind": "operations", "setup": [{"assign": "obj", "value": {
        "call": {"api": {"module": "demo", "name": "Buffer"}}, "args": [], "kwargs": {}}}],
        "run": [{"capture": {"builtin": "len", "args": [{"ref": "obj"}]}}]}
    validate_operations(program, "demo")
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


def test_profiled_selection_preserves_base_and_greedily_covers_exclusive_time():
    from harness.project_workloads import _workload, select_profiled_mix
    base_items = [_workload({"module": "demo", "function": f"f{i}", "args": [], "kwargs": {}},
                            "primary", i + 1, "valid") for i in range(3)]
    discovery_items = [_workload({"module": "demo", "function": f"f{i}", "args": [], "kwargs": {}},
                                 "primary", i + 1, "valid") for i in range(3)]
    discovery_items.extend(_workload({"module": "demo", "function": name, "args": [], "kwargs": {}},
                                     "primary", index, "valid")
                           for index, name in enumerate(("a", "b", "c", "d"), 1))
    evidence = {"results": [{"id": item["id"], "profile": {"hotspots": [{
        "path": "demo/core.py", "function": item["function"], "self_seconds": seconds}]}}
        for item, seconds in zip(discovery_items, (1, 1, 1, 7, 4, 2, 1))]}

    selected, report = select_profiled_mix(
        {"schema_version": 1, "workloads": base_items},
        {"schema_version": 1, "workloads": discovery_items}, evidence,
        target_coverage=.9)

    primaries = [row for row in selected["workloads"] if row["role"] == "primary"]
    assert [row["id"] for row in primaries[:3]] == [row["id"] for row in base_items]
    assert "a-primary-1" in [row["id"] for row in primaries]
    assert report["estimated_coverage"] >= .9
    assert report["selected_primary_count"] <= 8
    assert report["selected_regression_count"] <= 4


def test_profiled_selection_uses_stable_key_for_equal_gains():
    from harness.project_workloads import _workload, select_profiled_mix
    base = _workload({"module": "demo", "function": "base", "args": [], "kwargs": {}},
                     "primary", 1, "valid")
    alpha = _workload({"module": "demo", "function": "alpha", "args": [], "kwargs": {}},
                      "primary", 1, "valid")
    zeta = _workload({"module": "demo", "function": "zeta", "args": [], "kwargs": {}},
                     "primary", 1, "valid")
    items = [base, zeta, alpha]
    evidence = {"results": [{"id": row["id"], "profile": {"hotspots": [{
        "path": "demo/core.py", "function": row["function"], "self_seconds": 1}]}}
        for row in items]}
    selected, _ = select_profiled_mix({"schema_version": 1, "workloads": [base]},
        {"schema_version": 1, "workloads": items}, evidence, target_coverage=1.0)
    assert selected["workloads"][1]["function"] == "alpha"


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
    monkeypatch.setattr(project_workflow, '_reference_baseline_for_attribution', baseline)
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
