"""Literal public-API calls become the frozen workload manifest."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness.project_workloads import WorkloadSourceError, derive_workloads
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
