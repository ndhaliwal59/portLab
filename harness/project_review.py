"""Independent review tools, witness probes, and delivery fingerprints."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .git import Git
from .runtime import ROOT, dump
from .sandbox import Jail, sandbox_for
from .tools import Registry
from . import project_writer


def _make_review_witness_runner(task_root, package, reference_site, candidate_site,
                               reference_wheel_hash, candidate_wheel_hash, config):
    """Prepare repeatable offline probes against separate installed wheel roots."""
    task_root = Path(task_root)
    sites = {"reference": Path(reference_site).resolve(),
             "candidate": Path(candidate_site).resolve()}
    if any(not site.is_dir() for site in sites.values()):
        raise ValueError("review witness requires both pristine and candidate installed wheels")
    runner = ROOT / "harness/review_witness_runner.py"
    input_path = task_root / "runs/bundle/review-witness-input.json"
    receipt_file = task_root / "runs/bundle/review-witness-receipts.json"
    if receipt_file.is_file():
        prior_receipts = json.loads(receipt_file.read_text())
        changed = False
        for row in prior_receipts.get("receipts", []):
            if row.get("candidate_wheel_sha256") != candidate_wheel_hash and not row.get("stale"):
                row["stale"] = True
                row["stale_reason"] = "candidate wheel hash changed"
                changed = True
        if changed:
            from .runtime import dump
            dump(receipt_file, prior_receipts)
    sandboxes = {}
    for label, site in sites.items():
        sandbox = sandbox_for(task_root,
            [site, runner, ROOT / ".venv", task_root / "runs/bundle"], [],
            task_root / f"runs/sandbox/review-witness-{label}")
        sandbox.preflight()
        sandboxes[label] = sandbox

    def execute(source):
        from .review_witness_runner import _validate
        # Invalid probe syntax is a tool error, not matching library behavior.
        _validate(source)
        from .runtime import dump
        input_value = {"source": source, "package": package,
                       "site": str(sites["reference"])}
        outcomes = {}
        for label in ("reference", "candidate"):
            input_value["site"] = str(sites[label])
            dump(input_path, input_value)
            repeated = []
            for _ in range(2):
                result = sandboxes[label].run([str(ROOT / ".venv/bin/python"), "-I",
                    str(runner), str(input_path)], timeout=3, output_limit=30000)
                if result.timed_out:
                    repeated.append({"status": "inconclusive", "reason": "timeout"})
                elif result.returncode != 0:
                    repeated.append({"status": "inconclusive", "reason": "runner-failed",
                                     "detail": result.output[-1500:]})
                else:
                    try:
                        repeated.append(json.loads(result.output.strip().splitlines()[-1]))
                    except (ValueError, IndexError):
                        repeated.append({"status": "inconclusive", "reason": "invalid-runner-output",
                                         "detail": result.output[-1500:]})
            outcomes[label] = repeated
        stable = all(rows[0] == rows[1] and rows[0].get("status") != "inconclusive"
                     for rows in outcomes.values())
        import_error = any("ImportError" in row.get("exception", "") or
                            "ModuleNotFoundError" in row.get("exception", "")
                            for rows in outcomes.values() for row in rows)
        inconclusive = not stable or import_error
        difference = bool(stable and not import_error and
                          outcomes["reference"][0] != outcomes["candidate"][0])
        witness_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
        receipt_payload = {"schema_version": 2, "witness_hash": witness_hash, "source": source,
            "package": package,
            "reference_wheel_sha256": reference_wheel_hash,
            "candidate_wheel_sha256": candidate_wheel_hash,
            "outcomes": outcomes, "stable": stable,
            "inconclusive": inconclusive,
            "reproducible_difference": difference,
            "provenance": {"runner": "harness/review_witness_runner.py",
                "offline": True, "separate_installed_sites": True}}
        receipt_id = hashlib.sha256(json.dumps(receipt_payload, sort_keys=True,
            separators=(",", ":"), default=str).encode()).hexdigest()[:24]
        receipt = {"receipt_id": receipt_id, **receipt_payload}
        artifact = receipt_file
        prior = json.loads(artifact.read_text()) if artifact.is_file() else {"schema_version": 1, "receipts": []}
        prior["receipts"] = [row for row in prior.get("receipts", []) if row.get("receipt_id") != receipt_id]
        prior["receipts"].append(receipt)
        dump(artifact, prior)
        return receipt
    return execute


def _witness_sources(task_root, receipt_ids, reference_wheel_hash):
    """Resolve only controller-recorded, validated probes; never accept replacement source."""
    path = Path(task_root) / "runs/bundle/review-witness-receipts.json"
    rows = json.loads(path.read_text()).get("receipts", []) if path.is_file() else []
    receipts = {row["receipt_id"]: row for row in rows}
    from .review_witness_runner import _validate
    result = []
    for identifier in sorted(set(receipt_ids)):
        row = receipts.get(identifier)
        if row is None:
            raise ValueError("review witness receipt is missing: " + identifier)
        source = row.get("source")
        if not isinstance(source, str):
            raise ValueError("review witness has no retained source; it cannot be replayed: " + identifier)
        if hashlib.sha256(source.encode("utf-8")).hexdigest() != row.get("witness_hash"):
            raise ValueError("review witness source hash changed: " + identifier)
        if row.get("reference_wheel_sha256") != reference_wheel_hash:
            raise ValueError("review witness belongs to a different reference wheel: " + identifier)
        if not row.get("stable") or row.get("inconclusive") or not row.get("reproducible_difference"):
            raise ValueError("review regression requires an original reproducible difference: " + identifier)
        _validate(source)
        result.append(row)
    return result


def _review_regression_ids(task_root, findings, reference_wheel_hash, candidate_wheel_hash):
    path = Path(task_root) / "runs/bundle/review-witness-receipts.json"
    receipts = {row["receipt_id"]: row for row in json.loads(path.read_text()).get("receipts", [])} if path.is_file() else {}
    identifiers = set()
    for issue in findings.get("issues", []):
        if issue.get("category") != "behavioral":
            continue
        failing = {identifier for identifier in issue.get("evidence_receipt_ids", [])
                   if (row := receipts.get(identifier)) and row.get("reproducible_difference")
                   and row.get("candidate_wheel_sha256") == candidate_wheel_hash}
        if not failing and issue.get("severity") != "low":
            raise ValueError("blocking review finding has no current failing witness")
        identifiers.update(failing)
    rows = _witness_sources(task_root, identifiers, reference_wheel_hash)
    if any(row.get("candidate_wheel_sha256") != candidate_wheel_hash for row in rows):
        raise ValueError("review cited a witness from a different candidate wheel")
    return sorted(identifiers)


def _replay_review_witnesses(task_root, receipt_ids, runner, reference_wheel_hash, candidate_wheel_hash):
    """Re-execute historical failures on the current wheel, retaining fresh receipts."""
    rows = _witness_sources(task_root, receipt_ids, reference_wheel_hash)
    results = []
    for original in rows:
        fresh = runner(original["source"])
        reference = (fresh.get("outcomes") or {}).get("reference")
        candidate = (fresh.get("outcomes") or {}).get("candidate")
        reference_unchanged = reference == (original.get("outcomes") or {}).get("reference")
        passed = (fresh.get("reference_wheel_sha256") == reference_wheel_hash
            and fresh.get("candidate_wheel_sha256") == candidate_wheel_hash
            and fresh.get("witness_hash") == original["witness_hash"]
            and fresh.get("stable") is True and not fresh.get("inconclusive")
            and fresh.get("reproducible_difference") is False
            and reference_unchanged and bool(reference) and reference == candidate)
        results.append({"original_receipt_id": original["receipt_id"],
                        "receipt_id": fresh.get("receipt_id"), "witness_hash": original["witness_hash"],
                        "passed": bool(passed), "reference_unchanged": reference_unchanged,
                        "inconclusive": fresh.get("inconclusive"), "outcomes": fresh.get("outcomes")})
    return {"passed": all(row["passed"] for row in results), "replayed": len(results),
            "reference_wheel_sha256": reference_wheel_hash,
            "candidate_wheel_sha256": candidate_wheel_hash, "results": results}


def _implementation_review_registry(task_root, config, *, witness_runner=None,
                                    scope_validator=None, receipt_validator=None):
    task_root = Path(task_root)
    sandbox = sandbox_for(task_root,
        [task_root / "reference", task_root / "candidate", task_root / "runs/bundle",
         task_root / "OPTIMIZING.md", ROOT / "harness"], [],
        task_root / "runs/sandbox/implementation-review")
    sandbox.preflight()
    limits = config["limits"]
    page_bytes = min(limits["file_bytes"], 16 * 1024,
                     max(256, limits.get("context_compaction_bytes", 192 * 1024) // 8))
    jail = Jail(task_root, ["reference", "candidate", "runs/bundle", "OPTIMIZING.md"], [], page_bytes)
    return Registry(jail, None, Git(task_root), reviewer=True,
                    witness_runner=witness_runner, review_scope_validator=scope_validator,
                    witness_receipt_validator=receipt_validator)


def _pristine_review_source(task_root, source_target):
    task_root = Path(task_root)
    reference_root = (task_root / "reference").resolve()
    source = task_root / source_target
    if (not source.is_file() or source.is_symlink() or
            not source.resolve().is_relative_to(reference_root)):
        raise ValueError("pristine opportunity source is missing or unsafe for independent review")
    return source.read_text()


def _implementation_review_session(prompt):
    digest = hashlib.sha256(prompt.encode()).hexdigest()[:16]
    return "project-implementation-review-" + digest


def _implementation_review_prompt(task_root, prompt):
    """Send the review decision inputs inline and keep raw receipts accessible."""
    full = json.dumps(prompt, sort_keys=True, separators=(",", ":"))
    if len(full.encode()) <= 48 * 1024:
        return full

    digest = hashlib.sha256(full.encode()).hexdigest()[:16]
    raw_path = f"runs/bundle/review-context-{digest}.json"
    dump(task_root / raw_path, prompt)
    evidence = prompt["verification_evidence"]
    performance = evidence["performance"]
    comparison = performance.get("comparison") or {}
    pristine = prompt["pristine_reference_sources"]
    brief = {**prompt, "raw_review_context": project_writer._artifact_record(task_root, raw_path),
        "project": {key: prompt.get("project", {})[key] for key in
            ("name", "version", "package", "adapter", "contract", "source_hash", "configuration_hash")
            if key in prompt.get("project", {})},
        "pristine_reference_sources": pristine if len(json.dumps(pristine).encode()) <= 8 * 1024 else {},
        "pristine_reference_paths": sorted(pristine),
        "verification_evidence": {
            **{key: value for key, value in evidence.items()
               if key not in {"verification", "performance", "wheel_installation"}},
            "verification": {command: {key: receipt[key] for key in
                ("passed", "returncode", "timed_out", "tests_executed", "test_count", "final_wheel_sha256")
                if key in receipt} for command, receipt in evidence["verification"].items()},
            "performance": {**{key: performance[key] for key in (
                "measurement_role", "candidate_wheel_sha256", "outputs_equivalent", "native_calls_verified")
                if key in performance}, "comparison": {
                    "overall": comparison.get("overall"),
                    "regressions": comparison.get("regressions", []),
                    "cases": [{key: row[key] for key in ("id", "role", "speedup", "speedup_ci95")
                               if key in row} for row in comparison.get("cases", [])]}}}}
    diff = prompt["diff"]
    if len(diff.encode()) > 12 * 1024:
        diff_path = f"runs/bundle/review-diff-{digest}.patch"
        diff_file = task_root / diff_path
        if diff_file.is_symlink():
            raise ValueError("review diff artifact cannot be a symlink")
        diff_file.write_text(diff, encoding="utf-8")
        brief["diff"] = ""
        brief["diff_artifact"] = project_writer._artifact_record(task_root, diff_path)
    brief["review_instructions"] += (" Read the diff artifact if supplied and consult the listed pristine paths. "
        "The raw context is a receipt archive, not required reading from beginning to end; the inline "
        "verification summary is controller-owned and the raw artifact is for specific missing details. "
        "Use read_file with start_byte set to the previous next_byte whenever a page is truncated. "
        "Keep track of inspected paths and completed witnesses. Conclude with submit_review once "
        "the changed code and relevant behavior have been checked; do not repeatedly reread the receipt archive.")
    return json.dumps(brief, sort_keys=True, separators=(",", ":"))


def _delivery_paths(task_git, task_record):
    """Derive the reviewed candidate delta and reject changes without approval."""
    if not task_git.clean():
        raise ValueError("delivery requires a clean, checkpointed worktree")
    approved = set(task_record.get("declared_outputs", [])) | project_writer.WRITER_BOOTSTRAP_OUTPUTS
    if set(task_git.changed(task_record["writer_base"])) - approved:
        raise ValueError("delivery contains changes outside the recorded output scope")
    paths = [path for path in task_git.changed(task_record["parent_base"])
             if path.startswith("candidate/")]
    if not paths or set(paths) - approved:
        raise ValueError("delivery requires a nonempty, approved candidate diff")
    return paths


def _submission_fingerprint(task_git, paths, evidence):
    files = {}
    for path in sorted(paths):
        if task_git._run("ls-tree", "HEAD", "--", path):
            data = task_git._run("show", f"HEAD:{path}", strip=False, binary=True)
            files[path] = hashlib.sha256(data).hexdigest()
        else:
            files[path] = None
    payload = {"checkpoint": task_git.head(), "files": files, "evidence": evidence}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest(), files
