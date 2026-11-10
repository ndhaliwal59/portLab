"""Schemas and implementation of model-visible capabilities."""
from __future__ import annotations
import asyncio
import copy
from jsonschema import Draft202012Validator
from .project_analysis import MAX_NATIVE_CALLS_PER_PUBLIC_CALL


def obj(properties, required=None):
    return {"type": "object", "properties": properties, "required": required if required is not None else list(properties), "additionalProperties": False}


STRING = {"type": "string"}
STRINGS = {"type": "array", "items": STRING}
RESULT = obj({"status": {"enum": ["done", "blocked", "failed"]}, "files_changed": STRINGS, "deviations": STRINGS,
              "blockers": {"type": "array", "items": obj({"needs": STRING, "reason": STRING})}, "notes": STRING})
REVIEW = obj({"verdict": {"enum": ["approve", "changes_required"]}, "issues": {"type": "array", "items": obj({
    "severity": {"enum": ["critical", "high", "medium", "low"]}, "location": STRING, "description": STRING})}})
WORKLOAD = obj({"id": STRING, "module": STRING, "function": STRING,
                "role": {"enum": ["primary", "regression"]}, "args": {"type": "array"},
                "kwargs": {"type": "object"}, "native_observation_module": STRING,
                "native_calls_per_call": {"type": "integer", "minimum": 0,
                    "maximum": MAX_NATIVE_CALLS_PER_PUBLIC_CALL},
                "native_required": {"type": "boolean"}, "projection": {"type": "array"},
                "case": {"enum": ["valid", "invalid", "boundary", "fallback"]}},
               ["id", "module", "function", "role", "args", "kwargs"])
AUDIT_SPAN = obj({"start_index": {"type": "integer", "minimum": 0},
                  "end_index": {"type": "integer", "minimum": 0},
                  "stop_reason": STRING})
WORKLOAD_AUDIT = obj({"workload_id": STRING, "source_path": STRING,
                      "helper_entry_expectation": STRING, "fallback_behavior": STRING,
                      "role": {"enum": ["primary", "regression"]}})
SPAN_AUDIT = obj({"workload_id": STRING,
                  "spans": {"type": "array", "items": AUDIT_SPAN},
                  "pattern": STRING, "count": {"type": "integer", "minimum": 0},
                  "first_span": AUDIT_SPAN, "last_span": AUDIT_SPAN,
                  "exceptions": STRINGS}, ["workload_id"])
OPPORTUNITY = obj({"id": STRING, "module": STRING, "function": STRING, "file": STRING,
                   "line": {"type": "integer", "minimum": 1}, "reason": STRING,
                   "workload_ids": {"type": "array", "items": STRING},
                   "candidate_helper_calls_per_public_call": {"type": "object", "additionalProperties":
                       {"type": "integer", "minimum": 0,
                        "maximum": MAX_NATIVE_CALLS_PER_PUBLIC_CALL}},
                   "workload_audit": {"type": "array", "items": WORKLOAD_AUDIT},
                   "span_audit": {"type": "array", "items": SPAN_AUDIT},
                   "estimated_runtime_return": {"type": "number", "minimum": 0, "maximum": 1},
                   "estimated_memory_return": {"type": "number", "minimum": 0, "maximum": 1},
                   "string_index_policy": {"enum": ["not_applicable", "python_codepoint_indices",
                       "utf8_offsets_converted", "ascii_only_with_non_ascii_fallback"]},
                   "eligible_inputs": STRING, "fallback": STRING})
PLAN = obj({"summary": STRING, "workloads": {"type": "array", "items": WORKLOAD},
            "opportunities": {"type": "array", "items": OPPORTUNITY, "maxItems": 1}, "stop_reason": STRING},
           ["summary", "opportunities", "stop_reason"])
SCHEMAS = {
    "read_file": ("Read an approved file or list an approved directory.", obj({"path": STRING})),
    "write_file": ("Replace one declared task output file.", obj({"path": STRING, "content": STRING})),
    "patch_file": ("Replace one exact unique text block in a declared task output file. The old text must occur exactly once.",
                   obj({"path": STRING, "old_text": STRING, "new_text": STRING})),
    "run_cmd": ("Run a registered check, clippy, wheel, mapped_tests, or benchmark template. Omit selector for check/clippy/wheel/benchmark; mapped_tests accepts an exact mapped file. Wheel builds and installs the candidate into an isolated site directory.",
                obj({"command_id": {"enum": ["check", "clippy", "wheel", "mapped_tests", "benchmark"]}, "selector": STRING}, ["command_id"])),
    "commit_file": ("Request a local file-scoped checkpoint on this task branch. The harness owns Git.", obj({"path": STRING, "message": STRING})),
    "submit_result": ("Finish this writer session with a structured result.", RESULT),
    "submit_plan": ("Submit the single strongest candidate for this one-writer run, with exact per-workload native helper call counts. The controller retains any pinned workload manifest; include workloads only when no manifest was supplied. This role cannot edit source or tests.", PLAN),
    "submit_review": ("Finish this independent review session.", REVIEW),
}


class Registry:
    def __init__(self, jail, checks, git, reviewer=False, benchmarker=None, planner=False,
                 planner_reference="reference", planner_workloads=None):
        if reviewer and planner:
            raise ValueError("a registry cannot be both a reviewer and a planner")
        self.jail, self.checks, self.git, self.reviewer = jail, checks, git, reviewer
        self.planner = planner
        self.planner_reference = planner_reference
        self.planner_workloads = planner_workloads
        self.benchmarker = benchmarker
        self.names = (["read_file", "submit_review"] if reviewer else
                      ["read_file", "submit_plan"] if planner else
                      ["read_file", "write_file", "patch_file", "run_cmd", "commit_file", "submit_result"])

    @property
    def terminal_name(self):
        if "submit_review" in self.names:
            return "submit_review"
        if "submit_plan" in self.names:
            return "submit_plan"
        return "submit_result"

    def definitions(self):
        definitions = []
        for name in self.names:
            schema = copy.deepcopy(SCHEMAS[name][1])
            if name == "submit_plan" and self.planner_workloads is not None:
                schema["properties"].pop("workloads", None)
            definitions.append({"name": name, "description": SCHEMAS[name][0],
                                "input_schema": schema})
        return definitions

    async def execute(self, name, arguments):
        if name not in self.names:
            raise PermissionError("tool unavailable in this role")
        if name == "submit_plan" and self.planner_workloads is not None:
            arguments["workloads"] = self.planner_workloads["workloads"]
        Draft202012Validator(SCHEMAS[name][1]).validate(arguments)
        if name == "read_file":
            return self.jail.read(arguments["path"])
        if name == "write_file":
            return self.jail.write(arguments["path"], arguments["content"])
        if name == "patch_file":
            return self.jail.replace(arguments["path"], arguments["old_text"], arguments["new_text"])
        if name == "run_cmd":
            if arguments["command_id"] == "benchmark":
                if arguments.get("selector") is not None:
                    raise ValueError("benchmark requires a performance session and no selector")
                if self.benchmarker is not None:
                    return await asyncio.to_thread(self.benchmarker.run)
                if getattr(self.checks, "supports_benchmark", False):
                    return await asyncio.to_thread(self.checks.run, "benchmark")
                raise ValueError("benchmark requires a performance session and no selector")
            return await asyncio.to_thread(self.checks.run, **arguments)
        if name == "commit_file":
            self.jail.resolve(arguments["path"], write=True)
            return await asyncio.to_thread(self.git.checkpoint, arguments["path"], arguments["message"])
        if name == "submit_result":
            for path in arguments["files_changed"]:
                self.jail.resolve(path, write=True)
            if arguments["status"] == "done" and arguments["blockers"]:
                raise ValueError("done results cannot contain blockers")
        if name == "submit_plan":
            from .project_analysis import validate_workloads
            workload_items = (self.planner_workloads["workloads"] if self.planner_workloads is not None
                              else arguments.get("workloads", []))
            arguments["workloads"] = validate_workloads({"schema_version": 1,
                                                          "workloads": workload_items})["workloads"]
            ids = {item["id"] for item in arguments["workloads"]}
            primary_ids = [item["id"] for item in arguments["workloads"]
                           if item["role"] == "primary"]
            ranked = set()
            for opportunity in arguments["opportunities"]:
                if opportunity["id"] in ranked:
                    raise ValueError("opportunity IDs must be unique")
                ranked.add(opportunity["id"])
                if not set(opportunity["workload_ids"]).issubset(ids):
                    if self.planner_workloads is None:
                        raise ValueError("opportunity references an unknown frozen workload")
                    # The declared public workload set is authoritative. When
                    # the model supplies references from a generated set that
                    # was replaced by this pinned set, bind the opportunity to
                    # every declared primary workload so later checks measure
                    # the actual user-approved inputs.
                    opportunity["workload_ids"] = primary_ids
                source_file = opportunity["file"]
                if not source_file.startswith(self.planner_reference.rstrip("/") + "/"):
                    source_file = self.planner_reference.rstrip("/") + "/" + source_file
                opportunity["file"] = source_file
                self.jail.resolve(source_file)
        if name == "submit_review" and arguments["verdict"] == "approve" and arguments["issues"]:
            raise ValueError("approval cannot contain unresolved issues")
        return arguments
