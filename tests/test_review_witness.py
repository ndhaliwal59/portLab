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
    assert unsafe["status"] == "exception"
    assert unsafe["exception"].endswith("ValueError")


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
