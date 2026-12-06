"""Schemas and implementation of model-visible capabilities."""
from __future__ import annotations
import asyncio
import copy
import json
from jsonschema import Draft202012Validator
from .project_analysis import MAX_NATIVE_CALLS_PER_PUBLIC_CALL


def obj(properties, required=None):
    return {"type": "object", "properties": properties, "required": required if required is not None else list(properties), "additionalProperties": False}


STRING = {"type": "string"}
STRINGS = {"type": "array", "items": STRING}
DEFERRED = obj({"id": STRING, "reason": STRING})
RESULT = obj({"status": {"enum": ["done", "skip", "blocked", "failed"]}, "files_changed": STRINGS, "deviations": STRINGS,
              "skip_reason": {"type": "string", "minLength": 1, "maxLength": 2000},
              "blockers": {"type": "array", "items": obj({"needs": STRING, "reason": STRING})}, "notes": STRING,
              "implemented_member_ids": STRINGS, "native_entry_points": STRINGS,
              "deferred_members": {"type": "array", "items": DEFERRED},
              "supersedes_packet_ids": STRINGS,
              "native_calls_per_public_call": {"type": "object", "additionalProperties": {
                  "type": "integer", "minimum": 0, "maximum": MAX_NATIVE_CALLS_PER_PUBLIC_CALL}}},
             ["status", "files_changed", "deviations", "blockers", "notes",
              "implemented_member_ids", "native_entry_points"])
RESULT["allOf"] = [{"if": {"properties": {"status": {"const": "skip"}}},
                    "then": {"required": ["skip_reason"]}}]
REVIEW = obj({"verdict": {"enum": ["approve", "changes_required", "inconclusive"]},
    "reason": STRING, "issues": {"type": "array", "items": obj({
    "severity": {"enum": ["critical", "high", "medium", "low"]}, "location": STRING,
    "description": STRING, "category": {"enum": ["behavioral", "scope", "advisory"]},
    "evidence_receipt_ids": STRINGS, "artifact_paths": STRINGS},
    ["severity", "location", "description", "category"])}}, ["verdict", "issues"])


SCHEMAS = {
    "read_file": ("Read an approved file by line range or byte offset, or list an approved directory. Approved writable files that have not been created return exists=false and new_output=true; create them with write_file rather than rereading. A line larger than one page returns a nonempty UTF-8 chunk and next_byte.",
                  obj({"path": STRING, "start_line": {"type": "integer", "minimum": 1},
                       "max_lines": {"type": "integer", "minimum": 1, "maximum": 2000},
                       "start_byte": {"type": "integer", "minimum": 0}}, ["path"])),
    "write_file": ("Replace one declared task output file.", obj({"path": STRING, "content": STRING})),
    "patch_file": ("Replace one exact unique text block in a declared task output file. The old text must occur exactly once.",
                   obj({"path": STRING, "old_text": STRING, "new_text": STRING})),
    "run_cmd": ("Run a registered check, clippy, wheel, mapped_tests, smoke, diagnose, replay_review_witnesses, or benchmark template. Omit selectors for replay_review_witnesses: it builds the current wheel and replays all controller-recorded behavioral failures against pristine and candidate installations. It accepts no source or replacement probes. mapped_tests accepts exact approved test paths. Other templates take no selector.",
                obj({"command_id": {"enum": ["check", "clippy", "wheel", "mapped_tests", "smoke", "diagnose", "benchmark", "replay_review_witnesses"]},
                     "selector": STRING,
                     "selectors": {"type": "array", "items": STRING, "minItems": 1, "uniqueItems": True},
                     "test_ids": {"type": "array", "items": STRING, "minItems": 1, "uniqueItems": True}},
                    ["command_id"])),
    "commit_file": ("Request a local file-scoped checkpoint of the current contents on this task branch. Later edits require another checkpoint. The harness owns Git.", obj({"path": STRING, "message": STRING})),
    "submit_result": ("Finish this writer session with a structured result as the final tool call. A done result requires every changed output to be checkpointed. Use skip with a specific skip_reason to abandon an unsuccessful experiment; the controller restores this attempt's scoped edits through a new checkpoint. implemented_member_ids record what this experiment built. They do not have to cover every advisory suggestion.", RESULT),
    "submit_review": ("Finish this independent review session. Use approve for a supported approval, changes_required for evidence-backed findings, or inconclusive with a specific reason if required evidence is unavailable. Never approve merely because the review budget is ending.", REVIEW),
    "run_review_witness": ("Run a bounded probe(package) against pristine and candidate installed wheels in separate offline sandboxes. Inside probe, plain subclasses of str, bytes, bytearray, int, list, tuple or dict may override public methods. Private/dunder access, decorators, custom bases and metaclasses are forbidden. Cite the returned receipt for behavioral findings.", obj({"source": STRING})),
    "save_progress": ("Persist a concise progress checkpoint for recovery after context compaction or restart. Record the rationale, expected effect, and uncertainty. Do not claim an unmeasured boundary is already established.",
        obj({"decisions": STRINGS, "completed_work": STRINGS,
             "next_actions": STRINGS, "blockers": STRINGS,
             "rationale": STRING, "expected_effect": STRING, "uncertainty": STRING,
             "proposed_native_boundary": STRING, "native_representation": STRING,
             "measured_entry_points": STRINGS, "connected_helpers": STRINGS,
             "boundary_member_ids": STRINGS,
             "expected_crossing_counts": {"type": "object", "additionalProperties": {
                 "type": "integer", "minimum": 0}},
             "call_counts": {"type": "object", "additionalProperties": {"type": "integer", "minimum": 0}},
             "argument_shapes": STRING, "crossing_costs": STRING},
            ["rationale", "expected_effect", "uncertainty"])),
    "request_scope": ("Ask the controller for exact additional source files or new implementation files. The controller validates ownership and persists the grant before those paths can be written.",
        obj({"paths": STRINGS, "reason": STRING})),
    "request_native_dependencies": ("Ask the controller for exact crates from the offline catalog. The controller owns manifest and lock edits. This tool does not download packages.",
        obj({"crates": STRINGS, "reason": STRING})),
}


class Registry:
    def __init__(self, jail, checks, git, reviewer=False, benchmarker=None, allowed_commands=None,
                 witness_runner=None, review_scope_validator=None,
                 witness_receipt_validator=None, require_progress=False,
                 boundary_evaluator=None, scope_granter=None, dependency_granter=None):
        self.jail, self.checks, self.git, self.reviewer = jail, checks, git, reviewer
        self.benchmarker = benchmarker
        self.witness_runner = witness_runner
        self.review_scope_validator = review_scope_validator
        self.witness_receipt_validator = witness_receipt_validator
        self.boundary_evaluator = boundary_evaluator
        self.witness_receipts = {}
        self.progress_saved = False
        self.require_progress = bool(require_progress)
        self.scope_granter = scope_granter
        self.dependency_granter = dependency_granter
        self.allowed_commands = (set(allowed_commands) if allowed_commands is not None else
            {"check", "clippy", "wheel", "mapped_tests", "smoke", "benchmark"})
        if reviewer:
            self.names = ["read_file", "run_review_witness", "submit_review"]
        else:
            self.names = ["read_file", "write_file", "patch_file", "run_cmd", "commit_file",
                          "save_progress", "request_scope", "request_native_dependencies", "submit_result"]

    @property
    def terminal_name(self):
        if "submit_review" in self.names:
            return "submit_review"
        return "submit_result"

    def definitions(self):
        definitions = []
        for name in self.names:
            schema = copy.deepcopy(SCHEMAS[name][1])
            description = SCHEMAS[name][0]
            if name == "run_review_witness":
                from .review_witness_runner import WITNESS_INSTRUCTIONS
                description += " " + WITNESS_INSTRUCTIONS
            if name == "run_cmd":
                schema["properties"]["command_id"]["enum"] = sorted(self.allowed_commands)
                mapped_tests = sorted(getattr(self.checks, "mapped_tests", ()))
                if "mapped_tests" in self.allowed_commands and mapped_tests:
                    schema["properties"]["selector"]["enum"] = mapped_tests
                    schema["properties"]["selectors"]["items"]["enum"] = mapped_tests
                    description += " For mapped_tests, selectors must exactly match the listed approved project test paths."
                if self.allowed_commands == {"check"}:
                    schema["properties"] = {"command_id": schema["properties"]["command_id"]}
                    description = "Compile the candidate using the fixed check template. Supply only command_id."
                elif self.allowed_commands == {"check", "diagnose"}:
                    schema["properties"] = {"command_id": schema["properties"]["command_id"]}
                    description = ("Run check to compile, or diagnose to build and install the current wheel "
                                   "and measure the frozen paired public-call probe. Supply only command_id. "
                                   "Other command templates are unavailable in this writer role.")
            definitions.append({"name": name, "description": description,
                                "input_schema": schema})
        return definitions

    async def execute(self, name, arguments):
        if name not in self.names:
            raise PermissionError("tool unavailable in this role")
        Draft202012Validator(SCHEMAS[name][1]).validate(arguments)
        if name == "read_file":
            return self.jail.read(arguments["path"], arguments.get("start_line", 1),
                                  arguments.get("max_lines", 400), arguments.get("start_byte"))
        if name == "run_review_witness":
            if not self.reviewer or self.witness_runner is None:
                raise PermissionError("review witness execution is unavailable")
            receipt = await asyncio.to_thread(self.witness_runner, arguments["source"])
            self.witness_receipts[receipt["receipt_id"]] = receipt
            return receipt
        if name == "write_file":
            if self.require_progress and not self.progress_saved:
                raise ValueError("save the measured native boundary and representation with save_progress before editing")
            return self.jail.write(arguments["path"], arguments["content"])
        if name == "patch_file":
            if self.require_progress and not self.progress_saved:
                raise ValueError("save the measured native boundary and representation with save_progress before editing")
            return self.jail.replace(arguments["path"], arguments["old_text"], arguments["new_text"])
        if name == "run_cmd":
            if arguments["command_id"] not in self.allowed_commands:
                raise PermissionError("command unavailable in this worker role")
            if (arguments.get("selector") is not None and
                    arguments.get("selectors") is not None):
                raise ValueError("run_cmd accepts selector or selectors, not both")
            selectors = arguments.get("selectors")
            if selectors is not None and (not selectors or len(selectors) != len(set(selectors))):
                raise ValueError("selectors must be a non-empty list of unique paths")
            if arguments["command_id"] == "replay_review_witnesses":
                callback = getattr(self.checks, "replay_review_witnesses", None)
                if set(arguments) != {"command_id"} or callback is None:
                    raise ValueError("replay_review_witnesses accepts only command_id and controller-recorded probes")
                return await asyncio.to_thread(callback)
            if arguments["command_id"] == "benchmark":
                if arguments.get("selector") is not None or selectors is not None:
                    raise ValueError("benchmark requires a performance session and no selector")
                if self.benchmarker is not None:
                    return await asyncio.to_thread(self.benchmarker.run)
                if getattr(self.checks, "supports_benchmark", False):
                    return await asyncio.to_thread(self.checks.run, "benchmark")
                raise ValueError("benchmark requires a performance session and no selector")
            if arguments["command_id"] == "diagnose":
                callback = getattr(self.checks, "diagnose", None)
                if arguments.get("selector") is not None or selectors is not None or callback is None:
                    raise ValueError("diagnose requires a frozen controller diagnostic and no selector")
                return await asyncio.to_thread(callback)
            return await asyncio.to_thread(self.checks.run, **arguments)
        if name == "commit_file":
            self.jail.resolve(arguments["path"], write=True)
            return await asyncio.to_thread(self.git.checkpoint, arguments["path"], arguments["message"])
        if name == "request_scope":
            if self.scope_granter is None:
                raise PermissionError("scope changes are unavailable in this role")
            return self.scope_granter(arguments["paths"], arguments["reason"])
        if name == "request_native_dependencies":
            if self.dependency_granter is None:
                raise PermissionError("native dependency requests are unavailable in this role")
            return self.dependency_granter(arguments["crates"], arguments["reason"])
        if name == "save_progress":
            value = {key: list(arguments.get(key) or []) for key in
                     ("decisions", "completed_work", "next_actions", "blockers",
                      "measured_entry_points", "connected_helpers", "boundary_member_ids")}
            value.update({key: arguments.get(key, "") for key in
                ("rationale", "expected_effect", "uncertainty",
                 "proposed_native_boundary", "native_representation",
                 "argument_shapes", "crossing_costs")})
            value["call_counts"] = arguments.get("call_counts") or {}
            value["expected_crossing_counts"] = arguments.get("expected_crossing_counts") or {}
            if (not str(value["rationale"]).strip() or not str(value["expected_effect"]).strip()
                    or not str(value["uncertainty"]).strip()):
                raise ValueError("progress must record the rationale, expected effect, and uncertainty")
            if self.boundary_evaluator is not None:
                self.boundary_evaluator(value)
            if any(len(item) > 2000 for key in ("decisions", "completed_work", "next_actions", "blockers",
                                                 "measured_entry_points", "connected_helpers")
                   for item in value[key]):
                raise ValueError("progress entries are limited to 2,000 characters")
            if any(len(value[key]) > 4000 for key in
                   ("proposed_native_boundary", "native_representation", "argument_shapes", "crossing_costs")):
                raise ValueError("progress decision fields are limited to 4,000 characters")
            self.progress_saved = True
            return {"saved": True, "progress": value}
        if name == "submit_result":
            for path in arguments["files_changed"]:
                self.jail.resolve(path, write=True)
            if arguments["status"] == "done" and arguments["blockers"]:
                raise ValueError("done results cannot contain blockers")
            if arguments["status"] == "done":
                pending = await asyncio.to_thread(self.git.pending_changes)
                if pending:
                    raise ValueError("done result requires a clean checkpointed worktree; "
                        "uncheckpointed files: " + json.dumps(pending) + ". "
                        "Use commit_file for the current contents of each changed declared output, "
                        "then retry submit_result. Edits after an earlier checkpoint require a new checkpoint.")
                validate_result = getattr(self.checks, "validate_result", None)
                if validate_result is not None:
                    validate_result(arguments)
        if name == "submit_review":
            if arguments["verdict"] == "inconclusive" and not arguments.get("reason", "").strip():
                raise ValueError("an inconclusive review requires a specific missing-evidence reason")
            if arguments["verdict"] == "approve" and arguments["issues"]:
                raise ValueError("approval cannot contain unresolved issues")
            if arguments["verdict"] == "changes_required" and not arguments["issues"]:
                raise ValueError("changes_required needs at least one evidence-backed finding")
            for issue in arguments["issues"]:
                if issue["category"] == "behavioral" and issue["severity"] != "low":
                    cited = [self.witness_receipts.get(identifier)
                             for identifier in issue.get("evidence_receipt_ids", [])]
                    if not any(receipt and receipt.get("reproducible_difference") is True
                               for receipt in cited):
                        raise ValueError("blocking behavioral findings require a cited reproducible witness receipt")
                    if self.witness_receipt_validator is not None and not any(
                            receipt and receipt.get("reproducible_difference") is True and
                            self.witness_receipt_validator(receipt) for receipt in cited):
                        raise ValueError("cited witness receipt is stale; rerun it against the current candidate wheel")
                if issue["category"] == "scope":
                    paths = issue.get("artifact_paths", [])
                    if not paths or self.review_scope_validator is None or not all(
                            self.review_scope_validator(path) for path in paths):
                        raise ValueError("scope findings require controller-verified changed artifact paths")
                if issue["category"] == "advisory" and issue["severity"] != "low":
                    raise ValueError("advisory cleanup findings must remain low severity")
            if arguments["verdict"] == "changes_required" and all(
                    issue["category"] == "advisory" or issue["severity"] == "low"
                    for issue in arguments["issues"]):
                raise ValueError("advisory findings cannot request implementation repairs")
        return arguments
