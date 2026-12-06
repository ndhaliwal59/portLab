"""Offline replay of stateful compatibility failures on rebuilt candidates."""
import asyncio
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from harness import cumulative, project_review
from harness.config import load_config
from harness.sandbox import Jail
from harness.tools import Registry


REFERENCE = '''class Plan:
    def __init__(self):
        self.parsed = {"value": "zz"}
    def search(self, data):
        return data[self.parsed["value"]]
def compile(expression):
    return Plan()
cached = [1]
def literal():
    return cached
'''
BROKEN = '''class Plan:
    def __init__(self):
        self.parsed = {"value": "zz"}
        self.native = "zz"
        self.baseline = None
    def search(self, data):
        if self.baseline is None:
            self.baseline = dict(self.parsed)
        return data[self.native if self.baseline == self.parsed else self.parsed["value"]]
def compile(expression):
    return Plan()
def literal():
    return [1]
'''
AST_PROBE = '''def probe(package):
    plan = package.compile("zz")
    plan.parsed["value"] = "yy"
    return plan.search({"zz": 1, "yy": 2})
'''
ALIAS_PROBE = '''def probe(package):
    first = package.literal()
    first.append(2)
    return package.literal()
'''


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    reference, candidate = tmp_path / "reference", tmp_path / "candidate"
    for site, content in ((reference, REFERENCE), (candidate, BROKEN)):
        (site / "fixturepkg").mkdir(parents=True)
        (site / "fixturepkg/__init__.py").write_text(content)
    class LocalProbe:
        def preflight(self):
            pass
        def run(self, argv, **kwargs):
            result = subprocess.run(argv, capture_output=True, text=True, timeout=kwargs["timeout"],
                env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"})
            return SimpleNamespace(returncode=result.returncode, timed_out=False,
                                   output=result.stdout + result.stderr)
    monkeypatch.setattr(project_review, "sandbox_for", lambda *args: LocalProbe())
    def runner(wheel):
        return project_review._make_review_witness_runner(tmp_path, "fixturepkg", reference, candidate,
                                                         "reference-wheel", wheel, load_config())
    return tmp_path, reference, candidate, runner


def test_retained_sources_replay_ast_and_aliasing_failures_after_every_wheel_change(fixture):
    root, _, candidate, runner = fixture
    original = [runner("broken-wheel")(source) for source in (AST_PROBE, ALIAS_PROBE)]
    assert all(row["stable"] and row["reproducible_difference"] for row in original)
    identifiers = [row["receipt_id"] for row in original]
    matching = runner("broken-wheel")("def probe(package): return 1\n")
    findings = {"issues": [{"category": "behavioral", "evidence_receipt_ids": [*identifiers, matching["receipt_id"]]}]}
    assert project_review._review_regression_ids(root, findings, "reference-wheel", "broken-wheel") == sorted(identifiers)
    assert [row["source"] for row in original] == [AST_PROBE, ALIAS_PROBE]

    (candidate / "fixturepkg/__init__.py").write_text(REFERENCE)
    fixed = project_review._replay_review_witnesses(root, identifiers, runner("fixed-wheel"),
                                                   "reference-wheel", "fixed-wheel")
    assert fixed["passed"] and fixed["replayed"] == 2
    assert all(row["reference_unchanged"] for row in fixed["results"])
    assert all(row["receipt_id"] not in identifiers for row in fixed["results"])

    # A later performance edit cannot inherit the fixed wheel's matching proof.
    (candidate / "fixturepkg/__init__.py").write_text(BROKEN)
    regressed = project_review._replay_review_witnesses(root, identifiers, runner("performance-wheel"),
                                                       "reference-wheel", "performance-wheel")
    assert not regressed["passed"] and all(not row["passed"] for row in regressed["results"])
    assert len(json.loads((root / "runs/bundle/review-witness-receipts.json").read_text())["receipts"]) == 7


@pytest.mark.parametrize("damage, message", [("missing_source", "no retained source"),
    ("changed_source", "source hash changed"), ("reference", "different reference wheel")])
def test_replay_rejects_missing_changed_or_foreign_sources_before_execution(fixture, damage, message):
    root, _, _, runner = fixture
    original = runner("broken")(AST_PROBE)
    path = root / "runs/bundle/review-witness-receipts.json"
    saved = json.loads(path.read_text())
    row = saved["receipts"][0]
    if damage == "missing_source":
        del row["source"]
    elif damage == "changed_source":
        row["source"] = ALIAS_PROBE
    else:
        row["reference_wheel_sha256"] = "other-reference"
    path.write_text(json.dumps(saved))
    with pytest.raises(ValueError, match=message):
        project_review._replay_review_witnesses(root, [original["receipt_id"]],
            lambda source: pytest.fail("invalid source must not execute"), "reference-wheel", "new-wheel")


def test_replay_does_not_accept_inconclusive_or_changed_reference_outcomes(fixture):
    root, reference, candidate, runner = fixture
    original = runner("broken")(AST_PROBE)
    (reference / "fixturepkg/__init__.py").write_text(REFERENCE.replace('return data[self.parsed["value"]]', 'return 3'))
    (candidate / "fixturepkg/__init__.py").write_text((reference / "fixturepkg/__init__.py").read_text())
    result = project_review._replay_review_witnesses(root, [original["receipt_id"]], runner("new-wheel"),
                                                    "reference-wheel", "new-wheel")
    assert not result["passed"] and not result["results"][0]["reference_unchanged"]
    inconclusive = {**original, "candidate_wheel_sha256": "new-wheel", "stable": False,
                    "inconclusive": True, "reproducible_difference": False}
    result = project_review._replay_review_witnesses(root, [original["receipt_id"]], lambda source: inconclusive,
                                                    "reference-wheel", "new-wheel")
    assert not result["passed"]


def test_repair_command_cannot_replace_controller_probes(tmp_path):
    checks = SimpleNamespace(replay_review_witnesses=lambda: {"passed": True, "replayed": 2})
    registry = Registry(Jail(tmp_path, [], []), checks, None, allowed_commands={"replay_review_witnesses"})
    assert asyncio.run(registry.execute("run_cmd", {"command_id": "replay_review_witnesses"}))["passed"]
    for extra in ({"selector": "different-probe"}, {"test_ids": ["replacement"]}, {"source": "return True"}):
        with pytest.raises((ValueError, __import__("jsonschema").ValidationError)):
            asyncio.run(registry.execute("run_cmd", {"command_id": "replay_review_witnesses", **extra}))


def test_all_review_findings_survive_inline_feedback():
    findings = {"issues": [{"description": "FIRST_REQUIRED_FIX"}, {"description": "LAST_REQUIRED_FIX"}],
                "reason": "long explanation " * 1000}
    assert cumulative._repair_feedback({"stage": "review", "findings": findings})["findings"] == findings


def test_native_class_methods_are_valid_declared_and_observed_entries():
    extension = "demo._portlab_native"
    name = extension + ".Plan.eval"
    assert cumulative._repair_entry_points([], [name], extension) == [name]
    evidence = {"results": [{"native_timed_calls": {"symbols": {name: 1, extension + "other.eval": 2}}}]}
    assert cumulative._observed_native_entries(evidence, extension) == [name]
