"""Worker scopes, task handoffs, and checkpoint recovery for project runs."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path
import shutil

from .git import Git
from .project_analysis import workload_hash
from .runtime import ROOT, dump
from .discovery import SCHEMA as DISCOVERY_SCHEMA
from .sandbox import Jail
from .project_adapter import WriterScope
from .source_identity import load_index, pinned_source_file


NATIVE_BUILD_PATHS = {"candidate/native/Cargo.toml", "candidate/native/Cargo.lock"}


WRITER_BOOTSTRAP_OUTPUTS = NATIVE_BUILD_PATHS | {"candidate/native/src/lib.rs"}


def _prepare_writer_task(spec, run_id):
    """Create a fresh task branch and install the immutable PyO3 build adapter."""
    root = Path(spec.root)
    if not spec.adapter or not (root / "guide-approval.json").is_file():
        raise RuntimeError("a configured and approved project adapter is required")
    adapter = spec.adapter
    project_git = Git(root)
    task_id = "project-worker-" + run_id
    task_root = root / ".tasks" / task_id
    task_record = task_root / "runs/controller/project-task.json"
    if task_root.exists():
        if task_root.is_symlink():
            raise RuntimeError("existing worker task is missing its harness record")
        task_git = Git(task_root)
        if task_record.is_file():
            metadata = json.loads(task_record.read_text())
            if metadata.get("project_id") != spec.id or metadata.get("source_hash") != spec.source_hash or metadata.get("guide_hash") != spec.guide_hash or metadata.get("configuration_hash") != spec.configuration_hash:
                raise RuntimeError("existing worker task does not match this pinned project and approved guide")
            return task_root, metadata["writer_base"]
        # Recover a crash after worktree creation/checkpointing but before the
        # controller record was written. Only adopt the expected isolated
        # branch when it still descends directly from the unchanged project
        # head; never infer a base across unrelated project changes.
        if task_git._run("branch", "--show-current") != f"port/{task_id}":
            raise RuntimeError("existing worker task has no harness record or expected isolated branch")
        base = project_git.head()
        if task_git._run("merge-base", base, task_git.head()) != base:
            raise RuntimeError("existing worker task has no harness record and its parent project head changed")
    else:
        base = project_git.head()
        task_root.parent.mkdir(exist_ok=True)
        # The approved guide and its matching project metadata are local controller
        # inputs already present in the project checkout. Preserve them without
        # altering that checkout, then branch from its immutable source commit.
        project_git._run("worktree", "add", "-b", f"port/{task_id}", str(task_root), base)
        for name in ("OPTIMIZING.md", "project.json", "guide-approval.json"):
            shutil.copyfile(root / name, task_root / name)
        Git(task_root).checkpoint("OPTIMIZING.md", "Record approved project guide")
        Git(task_root).checkpoint("project.json", "Record approved project metadata")
        Git(task_root).checkpoint("guide-approval.json", "Record guide approval")
    native = task_root / "candidate/native"
    if native.is_symlink():
        raise RuntimeError("candidate native adapter directory must not be a symlink")
    native.mkdir(parents=True, exist_ok=True)
    template = ROOT / "harness/templates/project-pyo3"
    ext_leaf = adapter["extension_import_name"].split(".")[-1]
    cargo_manifest = native / "Cargo.toml"
    if not cargo_manifest.exists():
        cargo_text = (template / "Cargo.toml").read_text()
        cargo_text = cargo_text.replace('name = "_portlab_native"', f'name = "{ext_leaf}"')
        cargo_manifest.write_text(cargo_text)
    cargo_lock = native / "Cargo.lock"
    if not cargo_lock.exists():
        shutil.copyfile(template / "Cargo.lock", cargo_lock)
    native_src = native / "src"
    if native_src.is_symlink():
        raise RuntimeError("candidate native source directory must not be a symlink")
    native_src.mkdir(exist_ok=True)
    native_lib = native_src / "lib.rs"
    if not native_lib.exists():
        native_lib.write_text(f"use pyo3::prelude::*;\n\n#[pymodule]\nfn {ext_leaf}(_m: &Bound<'_, PyModule>) -> PyResult<()> {{ Ok(()) }}\n")
    task_git = Git(task_root)
    task_git.checkpoint("candidate/native/Cargo.toml", "Install locked PortLab PyO3 adapter")
    task_git.checkpoint("candidate/native/Cargo.lock", "Install locked PortLab PyO3 adapter")
    task_git.checkpoint("candidate/native/src/lib.rs", "Install locked PortLab PyO3 adapter")
    writer_base = task_git.head()
    dump(task_record, {"project_id": spec.id, "source_hash": spec.source_hash,
                       "guide_hash": spec.guide_hash, "configuration_hash": spec.configuration_hash, "parent_base": base,
                       "writer_base": writer_base})
    return task_root, writer_base


def _worker_changes_within_declared_outputs(changed, declared_outputs):
    """Validate a worker checkpoint against the complete declared output set."""
    return not (set(changed) - set(declared_outputs))


def _performance_recovery_summary(performance):
    """Keep only the actionable, machine-measured failure evidence for writer recovery."""
    if not isinstance(performance, dict) or performance.get("passed"):
        return None
    comparison = performance.get("comparison") or {}
    return {
        "outputs_equivalent": performance.get("outputs_equivalent"),
        "output_mismatches": performance.get("output_mismatches", []),
        "native_calls_verified": performance.get("native_calls_verified"),
        "native_call_diagnostics": performance.get("native_call_diagnostics", []),
        "regressions": comparison.get("regressions", []),
        "accepted_metrics": comparison.get("accepted_metrics", []),
        "cases": [{key: case.get(key) for key in (
            "id", "role", "speedup", "speedup_ci95", "reference_median_ns",
            "candidate_median_ns", "regression_supported", "regression_status")}
            for case in comparison.get("cases", [])],
        "failing_inputs": performance.get("output_mismatches", []),
    }


def _writer_recovery_receipts(events):
    """Carry bounded command evidence into a fresh serial writer conversation."""
    calls, receipts = {}, []
    for event in events:
        payload = event.get("payload", {})
        if not payload.get("session", "").startswith("project-writer"):
            continue
        if event.get("kind") == "message":
            message = payload.get("message", {})
            content = message.get("content", [])
            if message.get("role") == "assistant" and isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        calls[block.get("id")] = block.get("input")
        if event.get("kind") != "tool_result" or payload.get("name") != "run_cmd":
            continue
        receipt = payload.get("receipt", {})
        value = receipt.get("value", {})
        if not isinstance(value, dict):
            continue
        evidence = {key: value[key] for key in ("returncode", "timed_out", "passed", "blocker",
            "candidate_wheel_sha256", "error", "detail", "failures", "progress",
            "diagnostic_artifact", "diagnostic_sha256", "timeout_details") if key in value}
        if "native_timed_calls" in value:
            evidence["native_call_observations"] = value["native_timed_calls"]
            evidence["outputs_equivalent"] = value.get("outputs_equivalent")
            evidence["output_mismatches"] = value.get("output_mismatches", [])
        output = value.get("output")
        if isinstance(output, str):
            evidence["output"] = (output if len(output) <= 6000 else
                output[:4000] + "\n[controller shortened prior output]\n" + output[-2000:])
        if "comparison" in value:
            evidence["performance_failure"] = _performance_recovery_summary(value)
        receipts.append({"id": payload.get("id"), "command": calls.get(payload.get("id")),
                         "is_error": receipt.get("is_error"), "evidence": evidence})
    return receipts[-8:]


def _writer_recovery_constraints(events):
    """Summarize repeated failed commands so recovery changes code before retrying."""
    calls, attempts = {}, {}
    for event in events:
        payload = event.get("payload", {})
        if not payload.get("session", "").startswith("project-writer"):
            continue
        if event.get("kind") == "message":
            message = payload.get("message", {})
            content = message.get("content", [])
            if message.get("role") == "assistant" and isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        calls[block.get("id")] = block.get("input")
        if event.get("kind") != "tool_result" or payload.get("name") != "run_cmd":
            continue
        command = calls.get(payload.get("id"))
        if not isinstance(command, dict):
            continue
        receipt = payload.get("receipt", {})
        value = receipt.get("value", {})
        if not isinstance(value, dict):
            continue
        failed = (receipt.get("is_error") or value.get("timed_out") is True or
                  (isinstance(value.get("returncode"), int) and value["returncode"] != 0) or
                  value.get("passed") is False)
        key = (command.get("command_id"), json.dumps(command, sort_keys=True,
                                                     separators=(",", ":")))
        record = attempts.setdefault(key, {"command": command, "attempts": 0, "failures": 0,
                                            "timeouts": 0, "returncodes": [],
                                            "last_passed": False})
        record["attempts"] += 1
        record["last_passed"] = not failed
        if failed:
            record["failures"] += 1
            if value.get("timed_out") is True:
                record["timeouts"] += 1
            if isinstance(value.get("returncode"), int):
                record["returncodes"].append(value["returncode"])
    return [record for key, record in sorted(
        attempts.items(), key=lambda item: (item[0][0] or "", item[0][1] or ""))
        if record["failures"] and not record["last_passed"]][-8:]


def _validated_writer_scope(spec, opportunity, function_inventory):
    """Bind a task member to pinned source and the canonical discovery inventory."""
    relative = opportunity.get("file", "")
    if not isinstance(relative, str):
        raise ValueError("opportunity file must be a project-relative source path")
    source_rel = Path(relative)
    if source_rel.is_absolute() or ".." in source_rel.parts:
        raise ValueError("opportunity source mapping escapes the pinned project")
    source_path = source_rel.as_posix()
    reference_path = f"reference/{source_path}"
    package_root = Path(spec.import_root)
    configured = spec.adapter or {}
    if configured.get("package"):
        modules = configured.get("modules") or [configured["package"]]
        expected_roots = [package_root / Path(*item.split(".")) for item in modules]
        if not any(source_rel.is_relative_to(expected) for expected in expected_roots):
            raise ValueError("opportunity source is outside the configured package")
    elif configured.get("module_file") and source_rel.as_posix() != configured["module_file"]:
        raise ValueError("opportunity source does not match the configured single module")
    reference_root = Path(spec.root) / spec.reference
    reference_file = pinned_source_file(spec, reference_root, source_rel.as_posix())
    if reference_file is None:
        raise ValueError("opportunity source does not map to a regular pinned reference file")
    index = load_index({}, spec, reference_root, source_rel.as_posix())
    if index is None:
        raise ValueError("opportunity target is not the profiled function in pinned source")
    target_line = opportunity.get("line", 0)
    target_name = opportunity.get("function")
    matches = [region for region in index.regions
               if region.name == target_name and region.lineno == target_line
               and region.kind != "class_body"]
    if opportunity.get("qualname"):
        matches = [region for region in matches if region.qualname == opportunity["qualname"]]
    if not matches:
        raise ValueError("opportunity target is not the profiled function in pinned source")
    expected_id = f"{source_path}::{matches[0].qualname}::{target_line}"
    if (opportunity.get("id", expected_id) != expected_id or
            not any(row.get("id") == expected_id for row in function_inventory)):
        raise ValueError("opportunity target is absent from the discovery function inventory")
    candidate = (Path(spec.candidate) / source_rel).as_posix()
    outputs = (candidate, "candidate/native/src/lib.rs")
    context = ["OPTIMIZING.md", reference_path, candidate, "candidate/native/Cargo.toml",
               "candidate/native/src/lib.rs", "runs/bundle/worker-workloads.json",
               "runs/bundle/worker-baseline.json", "runs/bundle/discovery-evidence",
               "runs/bundle/native-smoke.json"]
    if configured.get("package"):
        for module in configured.get("modules") or [configured["package"]]:
            package_path = (package_root / Path(*module.split("."))).as_posix()
            context.extend([f"reference/{package_path}", f"candidate/{package_path}"])
    else:
        context.extend([f"reference/{source_rel.parent.as_posix()}",
                        f"candidate/{source_rel.parent.as_posix()}"])
    for test_root in configured.get("test_roots", []):
        context.append(f"candidate/{test_root}")
    readable = tuple(dict.fromkeys(context))
    mapped_tests = opportunity.get("tests") or list(spec.tests)
    if opportunity.get("tests_unspecific") or not mapped_tests:
        mapped_tests = list(spec.tests)
    return WriterScope(reference_path, outputs, readable, tuple(f"candidate/{test}" for test in mapped_tests),
                       "candidate/" + configured.get("extension_import_name", "").replace(".", "/"))


def _writer_workload_context(manifest):
    """Expose public inputs and actual constraints without provisional counts."""
    return {"schema_version": manifest["schema_version"],
        "boundary_rule": "Choose non-negative per-workload counts from smoke observations. Zero is allowed except that at least one primary workload must enter native code.",
        "workloads": [{**{key: value for key, value in item.items()
                            if key not in {"native_required", "native_calls_per_call"}},
            "native_call_constraint": ("must be zero: pinned Python fallback"
                if item.get("case") == "fallback" or not item.get("native_required")
                else "writer-chosen count; zero is allowed")}
            for item in manifest["workloads"]]}


def _stable_region_id(opportunity):
    """Prefer deterministic operation-task identity, preserving overlapping work."""
    task_id = opportunity.get("writer_task_id")
    if isinstance(task_id, str) and task_id:
        return task_id
    relative = opportunity.get("file", "")
    if relative.startswith("reference/"):
        relative = relative[len("reference/"):]
    qualname = opportunity.get("qualname") or opportunity.get("function", "")
    line = opportunity.get("line")
    relative = Path(relative).as_posix()
    if line in (None, ""):
        return f"{relative}::{qualname}"
    return f"{relative}::{qualname}::{line}"


def _next_ranked_region(inventory, completed_regions):
    """Select the highest-ranked region without a terminal experiment result."""
    completed = set(completed_regions)
    return next((item for item in inventory if _stable_region_id(item) not in completed), None)


def _inventory_member_executable(row):
    return (isinstance(row, dict) and isinstance(row.get("file"), str) and row.get("file") and
            isinstance(row.get("qualname"), str) and row.get("qualname") and
            isinstance(row.get("line"), int))


def _ranked_writer_regions(plan):
    """Queue every reachable measured task. Overlapping scopes stay in the queue."""
    members = {item["id"]: item for item in plan.get("function_inventory", []) or plan.get("opportunities", [])}
    regions = []
    for task in plan.get("tasks", []):
        if task.get("reachable") is False:
            continue
        member_ids = list(task.get("member_ids") or [])
        if not member_ids or any(not _inventory_member_executable(members.get(member_id))
                                 for member_id in member_ids):
            continue
        first = members[member_ids[0]]
        regions.append({**first, "writer_member_ids": member_ids,
            "writer_task_id": task["id"],
            "writer_module": first.get("file"), "operation": task.get("operation"),
            "task_objective": task.get("objective"),
            "task_context": task,
            "measured_seconds": task.get("measured_seconds", 0)})
    return regions


def _eligibility_inconsistency_payload(reason):
    return {"blockers": [reason],
        "blocker": {"stage": "discovery", "code": "empty-actionable-queue",
                    "reason": reason,
                    "remedy": "rebuild the research plan so every measured task can reach the worker"},
        "decision_state": "actionable"}


def _eligibility_inconsistency(plan, inventory):
    """Block an actionable plan that ranking selected but the queue cannot run."""
    if plan.get("schema") != DISCOVERY_SCHEMA or plan.get("decision_state") != "actionable":
        return None
    if inventory:
        return None
    return _eligibility_inconsistency_payload(
        "actionable discovery plan has no executable operation task")


def validate_scope_path(relative, task_root):
    """Exact candidate files only. Reference, tests, locks, and symlinks stay excluded."""
    path = Path(str(relative))
    if (path.is_absolute() or ".." in path.parts or ".git" in path.parts or
            "\\" in str(relative) or "\x00" in str(relative) or not path.suffix):
        raise ValueError(f"scope path is unsafe: {relative}")
    text = path.as_posix()
    if any(token in text for token in ("reference/", "/tests/", "Cargo.toml", "Cargo.lock",
                                        "pyproject.toml", "setup.py", "setup.cfg", ".env")):
        raise ValueError(f"scope path is excluded: {relative}")
    if not text.startswith("candidate/"):
        raise ValueError(f"scope path is outside the candidate package: {relative}")
    target = Path(task_root) / path
    if any(part.is_symlink() for part in (target, *target.parents)
           if part != Path(task_root).parent) or (target.exists() and target.is_dir()):
        raise ValueError(f"scope path is unsafe: {relative}")
    resolved = target.resolve()
    if Path(task_root).resolve() not in resolved.parents:
        raise ValueError(f"scope path escapes the task: {relative}")
    return target


def _boundary_helper_path(task_id):
    token = re.sub(r"[^A-Za-z0-9_]", "_", str(task_id or "operation"))
    if not token or token[0].isdigit():
        token = "b_" + token
    return f"candidate/native/src/boundary_{token}.rs"


def _exact_task_outputs(member_files, task_id):
    """Exact files one operation task may change. Never a directory or dependency."""
    outputs = []
    for relative in member_files:
        path = Path(str(relative))
        if path.is_absolute() or ".." in path.parts or not path.name or not path.suffix:
            raise ValueError("bridge path must be one project file")
        candidate = (Path("candidate") / path).as_posix()
        if candidate.endswith(("Cargo.toml", "Cargo.lock")) or "/tests/" in candidate or candidate.startswith("tests/"):
            raise ValueError("task outputs cannot change dependencies or tests")
        outputs.append(candidate)
    outputs.extend(["candidate/native/src/lib.rs", _boundary_helper_path(task_id)])
    unique = tuple(dict.fromkeys(outputs))
    if any(item.endswith("/") or Path(item).suffix == "" for item in unique):
        raise ValueError("directory-wide write grants are rejected")
    return unique


def _account_member_submission(assigned, implemented, deferred):
    """Record what this experiment built. Advisory members do not have to be partitioned."""
    del assigned
    implemented_ids = [str(item) for item in implemented or []]
    if len(implemented_ids) != len(set(implemented_ids)):
        raise ValueError("implemented_member_ids must be unique")
    rows = list(deferred or [])
    deferred_ids = []
    for row in rows:
        if not isinstance(row, dict) or not str(row.get("id") or "") or not str(row.get("reason") or "").strip():
            raise ValueError("each deferred member needs an id and a reason")
        deferred_ids.append(str(row["id"]))
    if len(deferred_ids) != len(set(deferred_ids)):
        raise ValueError("deferred member ids must be unique")
    if set(implemented_ids) & set(deferred_ids):
        raise ValueError("a member cannot be both implemented and deferred")
    return implemented_ids, rows


def _dependency_lock_hash(task_root):
    path = Path(task_root) / "candidate/native/Cargo.lock"
    if not path.is_file() or path.is_symlink():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _writer_task_contract(*, assigned_member_ids, task_objective, task_context,
                          readable, writable, mapped_tests, workloads,
                          extension_name, evidence, prompt_kind, repair_summary=None,
                          mapped_node_ids=(), continuation=None, new_outputs=()):
    """Inline task contract. Raw measurements stay in the referenced artifacts."""
    task_context = task_context if isinstance(task_context, dict) else {}
    bounded_task_context = {key: task_context.get(key) for key in (
        "operation", "scope", "entry_root", "root_evidence", "root_evidence_reason",
        "workload_ids", "measured_seconds",
        "confidence", "measurement_basis", "entry_calls", "entry_calls_by_workload",
        "member_contributions", "investigation_leads", "enclosing_entry_roots", "overlaps",
        "independent", "additive", "source_references", "call_edges",
        "hazards", "syntax_tags", "investigation_points", "evidence_limitations",
        "relevant_tests") if key in task_context}
    for key, limit in (("member_contributions", 40), ("source_references", 40),
                       ("call_edges", 80), ("relevant_tests", 80),
                       ("investigation_leads", 12), ("overlaps", 8),
                       ("enclosing_entry_roots", 8)):
        if isinstance(bounded_task_context.get(key), list):
            bounded_task_context[key] = bounded_task_context[key][:limit]
    constraints = []
    for item in workloads.get("workloads", []) if isinstance(workloads, dict) else []:
        constraints.append({"id": item.get("id"), "role": item.get("role"),
                            "native_call_constraint": item.get("native_call_constraint")})
    contract = {"contract": "portlab-writer-v3", "prompt_kind": prompt_kind,
        "objective": task_objective or "Investigate and improve the measured operation.",
        "task_context": bounded_task_context,
        "implementation_authority": "Choose the most effective algorithm, representation, native boundary, and fallback. Suggestions are advisory.",
        "assigned_member_ids": list(assigned_member_ids),
        "readable_paths": list(readable), "writable_paths": list(writable),
        "mapped_tests": list(mapped_tests),
        "mapped_pytest_nodes": list(mapped_node_ids)[:80],
        "workload_constraints": constraints,
        "workload_artifact": evidence.get("workloads"),
        "extension_name": extension_name,
        "evidence": [{"path": item["path"], "sha256": item["sha256"]} for item in evidence.get("artifacts", [])]}
    if new_outputs:
        contract["new_output_paths"] = list(new_outputs)
    if prompt_kind == "repair":
        contract["boundary_summary"] = repair_summary or {}
    if continuation:
        contract["continuation"] = continuation
    text = json.dumps(contract, sort_keys=True, separators=(",", ":"))
    if len(text.encode("utf-8")) > 48 * 1024:
        raise ValueError("writer contract exceeds the 48 KiB inline prompt limit")
    if "prior_search_round" in text:
        raise ValueError("writer contract must not embed a prior search round")
    return contract, text


def _artifact_record(root, relative):
    path = Path(root) / relative
    if not path.is_file():
        raise ValueError(f"referenced artifact is missing: {relative}")
    return {"path": relative, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _read_artifact_completely(jail, relative, expected_sha256):
    """Paginate an artifact to the end. An empty successful page is a delivery failure."""
    offset = 0
    pieces = []
    while True:
        page = jail.read(relative, start_byte=offset)
        content = page.get("content") or ""
        if page.get("truncated") and content == "":
            raise ValueError(f"empty page while reading {relative}")
        pieces.append(content)
        nxt = page.get("next_byte")
        if nxt is None:
            break
        if not isinstance(nxt, int) or nxt <= offset:
            raise ValueError(f"read of {relative} did not advance")
        offset = nxt
    text = "".join(pieces)
    if hashlib.sha256(text.encode("utf-8")).hexdigest() != expected_sha256:
        raise ValueError(f"artifact hash mismatch: {relative}")
    return text


def _validate_task_delivery(contract, jail, extension_name, mapped_tests):
    """Check the contract against the jail that the model will actually receive."""
    errors = []
    writable = list(contract.get("writable_paths") or [])
    granted = sorted(path.relative_to(jail.root).as_posix() for path in jail.writable)
    if sorted(writable) != granted:
        errors.append("writable paths do not match the tool grants")
    for relative in writable:
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts or not path.name or not path.suffix:
            errors.append(f"write grant is not one exact file: {relative}")
        if relative.endswith(("Cargo.toml", "Cargo.lock")) or "/tests/" in f"/{relative}":
            errors.append(f"write grant changes dependencies or tests: {relative}")
        target = jail.root / path
        if target.exists() and target.is_dir():
            errors.append(f"directory-wide write grant: {relative}")
    if contract.get("extension_name") != extension_name:
        errors.append("extension name does not match the configured adapter")
    if list(contract.get("mapped_tests") or []) != list(mapped_tests):
        errors.append("mapped test selectors do not match the approved tests")
    for item in contract.get("evidence") or []:
        try:
            _read_artifact_completely(jail, item["path"], item["sha256"])
        except (OSError, PermissionError, ValueError, UnicodeError) as error:
            errors.append(str(error))
    return errors


def _handoff_blocked(task_root, errors):
    reason = errors[0] if errors else "task contract failed delivery checks"
    return {"task": str(task_root), "blockers": list(errors),
        "blocker": {"stage": "handoff", "code": "task-delivery-invalid", "reason": reason,
            "remedy": "repair the task contract and tool grants before calling the model"},
        "optimization_pending": True}


def _select_writer_session(round_prefix, events):
    """Reuse an unfinished or paused writer session. Return the name and whether it is reused."""
    prefix = round_prefix + "-"
    names = {event["payload"].get("session", "") for event in events
             if str(event["payload"].get("session", "")).startswith(prefix)}
    indexes = [int(name.rsplit("-", 1)[1]) for name in names if name.rsplit("-", 1)[-1].isdigit()]
    latest_recovery = max(indexes, default=-1)
    if latest_recovery < 0:
        return f"{prefix}0", False
    latest_name = f"{prefix}{latest_recovery}"
    latest_events = [event for event in events if event["payload"].get("session") == latest_name]
    completed = any(event["kind"] == "agent_end" and
                    event["payload"].get("outcome", {}).get("status") not in
                    {"budget_exhausted", "output_limit", "api_pause"}
                    for event in latest_events)
    if not completed:
        return latest_name, True
    return f"{prefix}{latest_recovery + 1}", False


def _abandon_unanswered_api_pause(store, run_id, session):
    """Drop a client-timeout reservation so the same writer session can resume."""
    own = store.session_events(run_id, session)
    pauses = [event for event in own if event["kind"] == "api_pause"]
    if not pauses:
        return
    reservation = pauses[-1]["payload"].get("reservation")
    if not reservation:
        return
    settled = {event["payload"].get("reservation") for event in own if event["kind"] == "usage"}
    abandoned = {event["payload"].get("reservation") for event in own if event["kind"] == "abandoned_request"}
    if reservation in settled or reservation in abandoned:
        return
    store.abandon_request(run_id, reservation, "client timeout before a response body")


def _durable_writer_submission(store, run_id, session):
    for event in reversed(store.session_events(run_id, session)):
        payload = event["payload"]
        if event["kind"] == "agent_end":
            outcome = payload["outcome"]
            if outcome["status"] == "submitted" and (outcome.get("result") or {}).get("status") == "done":
                return outcome["result"]
        if event["kind"] == "tool_result" and payload.get("name") == "submit_result":
            receipt = payload["receipt"]
            if not receipt["is_error"] and receipt["value"].get("status") == "done":
                return receipt["value"]
    return None


def _project_command_timeout(command_id, command_timeout):
    """Wheel builds and mapped suites outlive check and Clippy."""
    if command_id in {"wheel", "mapped_tests"}:
        return 900
    return command_timeout


def _writer_report_is_blocked(outcome):
    """Check the submitted writer result, not the transport completion status."""
    result = getattr(outcome, "result", None)
    return isinstance(result, dict) and result.get("status") == "blocked"


def _resumed_frozen_task_manifest(task_bundle, *, filename="frozen-workloads"):
    """Load a same-run acceptance mix only when its controller lock matches."""
    from .project_analysis import validate_workloads
    task_bundle = Path(task_bundle)
    manifest_path = task_bundle / (filename + ".json")
    if not manifest_path.is_file():
        return None
    manifest = validate_workloads(json.loads(manifest_path.read_text()))
    digest = workload_hash(manifest)
    lock_path = task_bundle / (filename + ".lock.json")
    lock = json.loads(lock_path.read_text()) if lock_path.is_file() else {}
    if lock.get("sha256") != digest:
        raise ValueError("resumed worker task has an invalid frozen workload lock")
    return manifest, digest


def _writer_failure_record(task_root, session, region_id, attempt, checkpoint, command, receipt):
    """Preserve bounded diagnostics for the next attempt."""
    workload_errors = receipt.get("output_mismatches") or receipt.get("native_call_diagnostics") or []
    detail = receipt.get("reason") or receipt.get("blocker") or receipt.get("output") or receipt.get("detail")
    record = {"task_id": region_id, "attempt": session, "parent_checkpoint": attempt["base"],
              "failed_checkpoint": checkpoint, "failed_check": command,
              "next_check": ("smoke" if command == "benchmark" else
                             "check" if command in {"submit_result", "provider"} else command),
              "diagnostic": str(detail or "validation failed")[-1800:],
              "workload_ids": sorted({str(row.get("workload_id") or row.get("id"))
                                      for row in workload_errors[:12]
                                      if isinstance(row, dict) and (row.get("workload_id") or row.get("id"))}),
              "diagnostic_examples": [str(row)[:450] for row in workload_errors[:3]]}
    relative = f"runs/bundle/writer-failure-{session}.json"
    dump(task_root / relative, {**record, "receipt": {
        key: receipt[key] for key in ("returncode", "timed_out", "blocker", "failures",
                                     "output_mismatches", "native_call_diagnostics")
        if key in receipt}})
    return {**record, "artifact": _artifact_record(task_root, relative)}


def _writer_retry_diagnostic(store, run_id, session, reason):
    """Carry the last failed local check into a fresh writer session."""
    commands = {}
    latest = ("submit_result", {"reason": reason})
    for event in store.session_events(run_id, session):
        payload = event["payload"]
        if event["kind"] == "message" and payload["message"].get("role") == "assistant":
            content = payload["message"].get("content")
            for block in content if isinstance(content, list) else ():
                if isinstance(block, dict) and block.get("name") == "run_cmd":
                    commands[block.get("id")] = (block.get("input") or {}).get("command_id")
        if event["kind"] == "tool_result" and payload.get("name") == "run_cmd":
            receipt = payload["receipt"]
            value = receipt["value"]
            if (receipt["is_error"] or value.get("passed") is False or
                    value.get("returncode") not in (None, 0) or value.get("timed_out")):
                latest = (commands.get(payload["id"]) or "submit_result", value)
    return latest


def _checkpoint_writer_repair(task_git, attempt):
    """Keep scoped edits on the worker branch for a bounded same-round retry."""
    pending = task_git.pending_changes()
    allowed = set(attempt["writable"]) | set(attempt.get("controller_outputs", []))
    changed = task_git.changed(attempt["base"])
    if not _worker_changes_within_declared_outputs(set(changed) | set(pending), allowed):
        raise ValueError("writer repair contains changes outside its declared outputs")
    jail = Jail(task_git.root, [], list(allowed))
    for path in pending:
        target = jail.resolve(path, write=True)
        if target.exists() and not target.is_file():
            raise ValueError("writer repair can checkpoint only regular files")
    task_git.commit_outputs(pending, "Checkpoint candidate for bounded writer repair")
    return task_git.head() if changed else None


def _restore_candidate_outputs(task_git, commit, outputs, *, message="Restore best verified optimizer candidate"):
    """Restore the complete allowed output set through a new checkpoint."""
    if task_git.root.is_symlink() or task_git.root.parent.is_symlink():
        raise PermissionError("optimizer restore worktree path contains a symlink")
    for relative in sorted(set(outputs) & set(task_git.changed(commit))):
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("optimizer restore path escapes the task tree")
        target = task_git.root / path
        if any(parent.is_symlink() for parent in (target, *target.parents)
               if parent != task_git.root.parent):
            raise PermissionError("optimizer restore path contains a symlink")
        try:
            task_git._run("cat-file", "-e", f"{commit}:{relative}")
            task_git._run("restore", f"--source={commit}", "--worktree", "--", relative)
        except subprocess.CalledProcessError:
            if target.exists():
                target.unlink()
        task_git.checkpoint(relative, message)


def _restore_review_checkpoint_if_needed(task_git, optimizer_state, outputs):
    """Restore the retained candidate when resuming a completed search plateau."""
    resuming_plateau = (optimizer_state.get("phase") == "review_pending" and
                        int(optimizer_state.get("no_gain_streak", 0)) >= 2)
    best_commit = optimizer_state.get("best_commit")
    if not resuming_plateau or not best_commit or task_git.head() == best_commit:
        return False
    _restore_candidate_outputs(task_git, best_commit, outputs)
    return True
