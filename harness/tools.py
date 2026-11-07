"""Schemas and implementation of model-visible capabilities."""
from __future__ import annotations
import asyncio
from jsonschema import Draft202012Validator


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
                "native_calls_per_call": {"type": "integer", "minimum": 0, "maximum": 1000},
                "native_required": {"type": "boolean"}, "projection": {"type": "array"},
                "case": {"enum": ["valid", "invalid", "boundary", "fallback"]}},
               ["id", "module", "function", "role", "args", "kwargs"])
OPPORTUNITY = obj({"id": STRING, "module": STRING, "function": STRING, "file": STRING,
                   "line": {"type": "integer", "minimum": 1}, "reason": STRING,
                   "workload_ids": {"type": "array", "items": STRING},
                   "estimated_runtime_return": {"type": "number", "minimum": 0, "maximum": 1},
                   "estimated_memory_return": {"type": "number", "minimum": 0, "maximum": 1},
                   "eligible_inputs": STRING, "fallback": STRING})
PLAN = obj({"summary": STRING, "workloads": {"type": "array", "items": WORKLOAD},
            "opportunities": {"type": "array", "items": OPPORTUNITY}, "stop_reason": STRING})
SCHEMAS = {
    "read_file": ("Read an approved file or list an approved directory.", obj({"path": STRING})),
    "write_file": ("Replace one declared task output file.", obj({"path": STRING, "content": STRING})),
    "patch_file": ("Replace one exact unique text block in a declared task output file. The old text must occur exactly once.",
                   obj({"path": STRING, "old_text": STRING, "new_text": STRING})),
    "run_cmd": ("Run a registered check, clippy, wheel, mapped_tests, or benchmark template. Omit selector for check/clippy/wheel/benchmark; mapped_tests accepts an exact mapped file. Wheel builds and installs the candidate into an isolated site directory.",
                obj({"command_id": {"enum": ["check", "clippy", "wheel", "mapped_tests", "benchmark"]}, "selector": STRING}, ["command_id"])),
    "commit_file": ("Request a local file-scoped checkpoint on this task branch. The harness owns Git.", obj({"path": STRING, "message": STRING})),
    "submit_result": ("Finish this writer session with a structured result.", RESULT),
    "submit_plan": ("Submit the complete ranked hotspot inventory and frozen JSON workloads. This role cannot edit source or tests.", PLAN),
    "submit_review": ("Finish this independent review session.", REVIEW),
}


class Registry:
    def __init__(self, jail, checks, git, reviewer=False, benchmarker=None, planner=False):
        if reviewer and planner:
            raise ValueError("a registry cannot be both a reviewer and a planner")
        self.jail, self.checks, self.git, self.reviewer = jail, checks, git, reviewer
        self.planner = planner
        self.benchmarker = benchmarker
        self.names = (["read_file", "run_cmd", "submit_review"] if reviewer else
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
        return [{"name": name, "description": SCHEMAS[name][0], "input_schema": SCHEMAS[name][1]} for name in self.names]

    async def execute(self, name, arguments):
        if name not in self.names:
            raise PermissionError("tool unavailable in this role")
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
            arguments["workloads"] = validate_workloads({"schema_version": 1,
                                                          "workloads": arguments["workloads"]})["workloads"]
            ids = {item["id"] for item in arguments["workloads"]}
            ranked = set()
            for opportunity in arguments["opportunities"]:
                if opportunity["id"] in ranked:
                    raise ValueError("opportunity IDs must be unique")
                ranked.add(opportunity["id"])
                if not set(opportunity["workload_ids"]).issubset(ids):
                    raise ValueError("opportunity references an unknown frozen workload")
                self.jail.resolve(opportunity["file"])
        if name == "submit_review" and arguments["verdict"] == "approve" and arguments["issues"]:
            raise ValueError("approval cannot contain unresolved issues")
        return arguments
