import json
import subprocess
import sys

import pytest

from harness.git import Git
from harness.sandbox import Jail
from harness.tools import Registry


RUNNER = __import__("pathlib").Path(__file__).resolve().parents[1] / "harness/review_witness_runner.py"


def _probe(site, package, source, tmp_path, timeout=3):
    config = tmp_path / "input.json"
    config.write_text(json.dumps({"site": str(site), "package": package, "source": source}))
    result = subprocess.run([sys.executable, "-I", str(RUNNER), str(config)],
        capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode:
        return {"status": "runner-failed", "detail": result.stderr[-1000:]}
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_probe_runs_against_two_installed_sites_and_finds_deterministic_difference(tmp_path):
    ref, candidate = tmp_path / "ref", tmp_path / "candidate"
    for site in (ref, candidate):
        (site / "fixturepkg").mkdir(parents=True)
    (ref / "fixturepkg/__init__.py").write_text("def decode(value): return value\n")
    (candidate / "fixturepkg/__init__.py").write_text("def decode(value): return value[::-1]\n")
    source = "def probe(package):\n    return package.decode(b'abc')\n"

    outcomes = [_probe(site, "fixturepkg", source, tmp_path) for site in (ref, candidate)]

    assert outcomes == [{"status": "return", "value": {"bytes_hex": "616263"}},
                        {"status": "return", "value": {"bytes_hex": "636261"}}]


def test_probe_import_failure_and_nondeterminism_are_inconclusive(tmp_path):
    source = "def probe(package):\n    return package.value()\n"
    missing = _probe(tmp_path / "empty", "missing_package", source, tmp_path)
    assert missing["status"] == "exception"
    assert "ModuleNotFoundError" in missing["exception"]

    site = tmp_path / "random-site"
    (site / "randompkg").mkdir(parents=True)
    (site / "randompkg/__init__.py").write_text(
        "import random\ndef value(): return random.random()\n")
    repeated = [_probe(site, "randompkg", source, tmp_path) for _ in range(2)]
    assert repeated[0] != repeated[1]


def test_probe_timeout_and_unsafe_syntax_are_rejected(tmp_path):
    site = tmp_path / "slow-site"
    (site / "slowpkg").mkdir(parents=True)
    (site / "slowpkg/__init__.py").write_text("def hang():\n    while True: pass\n")
    source = "def probe(package):\n    return package.hang()\n"
    with pytest.raises(subprocess.TimeoutExpired):
        _probe(site, "slowpkg", source, tmp_path, timeout=.25)
    unsafe = _probe(site, "slowpkg", "import os\ndef probe(package): return 1\n", tmp_path)
    assert unsafe["status"] == "inconclusive"
    assert unsafe["reason"] == "invalid-witness"


def test_reviewer_can_reproduce_native_bytes_narrowing_with_a_str_subclass(tmp_path):
    for kind in ("reference", "candidate"):
        package = tmp_path / kind / "fixturepkg"
        package.mkdir(parents=True)
        body = "def decode(value):\n    encoded = value.encode('ascii')\n"
        if kind == "candidate":
            body += "    if type(encoded) is not bytes: raise TypeError('native requires bytes')\n"
        body += "    return encoded.decode('ascii')\n"
        (package / "__init__.py").write_text(body)
    source = '''def probe(package):
    class Text(str):
        def encode(self, encoding="utf-8", errors="strict"):
            return bytearray(str.encode(self, encoding, errors))
    return package.decode(Text("abc"))
'''
    reference = _probe(tmp_path / "reference", "fixturepkg", source, tmp_path)
    candidate = _probe(tmp_path / "candidate", "fixturepkg", source, tmp_path)
    assert reference == {"status": "return", "value": "abc"}
    assert candidate["exception"] == "builtins.TypeError"


@pytest.mark.parametrize("declaration", [
    "class Text(package.Base):\n        pass",
    "class Text(str, metaclass=package.Meta):\n        pass",
    "class Text(str):\n        def __getattribute__(self, name):\n            return 1",
    "class Text(str):\n        value = package.side_effect()",
    "class Text(str):\n        @package.decorate\n        def encode(self):\n            return 1",
    "class str(bytes):\n        pass",
])
def test_subclass_probe_cannot_expand_the_witness_jail(tmp_path, declaration):
    from harness.review_witness_runner import _validate
    with pytest.raises(ValueError):
        _validate("def probe(package):\n    " + declaration + "\n    return 1\n")


def test_behavioral_review_needs_current_reproducible_witness(tmp_path):
    registry = Registry(Jail(tmp_path, [], [], 4096), None, Git(tmp_path), reviewer=True,
        witness_runner=lambda _source: {"receipt_id": "receipt-1", "reproducible_difference": True},
        witness_receipt_validator=lambda _receipt: True)
    receipt = __import__("asyncio").run(registry.execute("run_review_witness", {"source": "def probe(package): return 1"}))
    issue = {"severity": "high", "location": "candidate/decoder.py", "description": "Different output",
             "category": "behavioral", "evidence_receipt_ids": [receipt["receipt_id"]]}
    result = {"verdict": "changes_required", "issues": [issue]}
    assert __import__("asyncio").run(registry.execute("submit_review", result)) == result
    registry.witness_receipt_validator = lambda _receipt: False
    with pytest.raises(ValueError, match="stale"):
        __import__("asyncio").run(registry.execute("submit_review", result))


def test_invalid_probe_is_rejected_before_comparing_installed_sites(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from harness import project_review
    from harness.config import load_config
    sites = [tmp_path / "reference", tmp_path / "candidate"]
    for site in sites:
        site.mkdir()
    monkeypatch.setattr(project_review, "sandbox_for", lambda *args:
        SimpleNamespace(preflight=lambda: None, run=lambda *args, **kwargs:
            pytest.fail("invalid source must not execute in either installed site")))
    execute = project_review._make_review_witness_runner(tmp_path, "fixturepkg", *sites,
                                                        "reference-hash", "candidate-hash", load_config())
    with pytest.raises(ValueError, match="LShift"):
        execute("def probe(package): return 1 << 32")
    assert not (tmp_path / "runs/bundle/review-witness-receipts.json").exists()


def test_inconclusive_review_requires_specific_evidence_gap(tmp_path):
    registry = Registry(Jail(tmp_path, [], [], 4096), None, Git(tmp_path), reviewer=True)
    verdict = {"verdict": "inconclusive", "issues": []}
    with pytest.raises(ValueError, match="specific"):
        __import__("asyncio").run(registry.execute("submit_review", verdict))
    verdict["reason"] = "The required reference fixture was unavailable"
    assert __import__("asyncio").run(registry.execute("submit_review", verdict)) == verdict


def test_witness_feedback_explains_replacements_without_expanding_permissions():
    from harness.review_witness_runner import _validate, WITNESS_INSTRUCTIONS
    examples = [('def probe(package):\n    import os\n', 'without imports'),
                ('def probe(package):\n    return (x for x in range(3))\n', 'list comprehension'),
                ('def probe(package):\n    try:\n        return package.call()\n    except Exception:\n        return None\n', 'runner capture')]
    for source, hint in examples:
        with pytest.raises(ValueError, match=hint):
            _validate(source)
    assert 'Available builtins:' in WITNESS_INSTRUCTIONS
    _validate('def probe(package):\n    return [x for x in range(3)]\n')
