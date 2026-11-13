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
RESULT = obj({"status": {"enum": ["done", "blocked", "failed"]}, "files_changed": STRINGS, "deviations": STRINGS,
              "blockers": {"type": "array", "items": obj({"needs": STRING, "reason": STRING})}, "notes": STRING,
              "native_calls_per_public_call": {"type": "object", "additionalProperties": {
                  "type": "integer", "minimum": 0, "maximum": MAX_NATIVE_CALLS_PER_PUBLIC_CALL}}},
             ["status", "files_changed", "deviations", "blockers", "notes"])
REVIEW = obj({"verdict": {"enum": ["approve", "changes_required"]}, "issues": {"type": "array", "items": obj({
    "severity": {"enum": ["critical", "high", "medium", "low"]}, "location": STRING, "description": STRING})}})


class ResearchClosed(RuntimeError):
    """The research session has used its rejection cap and must stop."""


SCHEMAS = {
    "read_file": ("Read an approved file or list an approved directory.", obj({"path": STRING})),
    "write_file": ("Replace one declared task output file.", obj({"path": STRING, "content": STRING})),
    "patch_file": ("Replace one exact unique text block in a declared task output file. The old text must occur exactly once.",
                   obj({"path": STRING, "old_text": STRING, "new_text": STRING})),
    "run_cmd": ("Run a registered check, clippy, wheel, mapped_tests, smoke, or benchmark template. Omit selector for check/clippy/wheel/smoke/benchmark; mapped_tests accepts one exact mapped file with selector, or several exact mapped files with selectors. Wheel builds and installs the candidate into an isolated site directory. Smoke runs one untimed public call per workload.",
                obj({"command_id": {"enum": ["check", "clippy", "wheel", "mapped_tests", "smoke", "benchmark"]},
                     "selector": STRING,
                     "selectors": {"type": "array", "items": STRING, "minItems": 1, "uniqueItems": True}},
                    ["command_id"])),
    "commit_file": ("Request a local file-scoped checkpoint of the current contents on this task branch. Later edits require another checkpoint. The harness owns Git.", obj({"path": STRING, "message": STRING})),
    "submit_result": ("Finish this writer session with a structured result as the final tool call. A done result requires every changed output to be checkpointed and includes native_calls_per_public_call after the Rust boundary is chosen.", RESULT),
    "submit_review": ("Finish this independent review session.", REVIEW),
}


class Registry:
    def __init__(self, jail, checks, git, reviewer=False, benchmarker=None, planner=False,
                 planner_reference="reference", planner_workloads=None,
                 allowed_commands=None, planner_mode="opportunities", research_session=None):
        if reviewer and planner:
            raise ValueError("a registry cannot be both a reviewer and a planner")
        self.jail, self.checks, self.git, self.reviewer = jail, checks, git, reviewer
        self.planner = planner
        self.planner_reference = planner_reference
        self.planner_workloads = planner_workloads
        self.planner_mode = planner_mode
        self.research_session = research_session
        self.benchmarker = benchmarker
        self.allowed_commands = (set(allowed_commands) if allowed_commands is not None else
            {"check", "clippy", "wheel", "mapped_tests", "smoke", "benchmark"})
        if planner:
            raise ValueError("discovery is deterministic and has no planner tools")
        if reviewer:
            self.names = ["read_file", "submit_review"]
        else:
            self.names = ["read_file", "write_file", "patch_file", "run_cmd", "commit_file", "submit_result"]

    @property
    def terminal_name(self):
        if "submit_review" in self.names:
            return "submit_review"
        return "submit_result"

    def definitions(self):
        definitions = []
        for name in self.names:
            schema = copy.deepcopy(SCHEMAS[name][1])
            if name == "run_cmd":
                schema["properties"]["command_id"]["enum"] = sorted(self.allowed_commands)
            definitions.append({"name": name, "description": SCHEMAS[name][0],
                                "input_schema": schema})
        return definitions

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
            if arguments["command_id"] not in self.allowed_commands:
                raise PermissionError("command unavailable in this worker role")
            if (arguments.get("selector") is not None and
                    arguments.get("selectors") is not None):
                raise ValueError("run_cmd accepts selector or selectors, not both")
            selectors = arguments.get("selectors")
            if selectors is not None and (not selectors or len(selectors) != len(set(selectors))):
                raise ValueError("selectors must be a non-empty list of unique paths")
            if arguments["command_id"] == "benchmark":
                if arguments.get("selector") is not None or selectors is not None:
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
            if arguments["status"] == "done":
                pending = await asyncio.to_thread(self.git.pending_changes)
                if pending:
                    raise ValueError("done result requires a clean checkpointed worktree; "
                        "uncheckpointed files: " + json.dumps(pending) + ". "
                        "Use commit_file for the current contents of each changed declared output, "
                        "then retry submit_result. Edits after an earlier checkpoint require a new checkpoint.")
        if name == "submit_review" and arguments["verdict"] == "approve" and arguments["issues"]:
            raise ValueError("approval cannot contain unresolved issues")
        return arguments
