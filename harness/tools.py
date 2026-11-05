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
SCHEMAS = {
    "read_file": ("Read an approved file or list an approved directory.", obj({"path": STRING})),
    "write_file": ("Replace one declared task output file.", obj({"path": STRING, "content": STRING})),
    "run_cmd": ("Run a fixed check, clippy, build, mapped_tests, or benchmark template. Omit selector for check/clippy/build/benchmark; mapped_tests accepts an exact mapped file. Benchmark verifies behavior and rebuilds release code before timing.",
                obj({"command_id": {"enum": ["check", "clippy", "build", "mapped_tests", "benchmark"]}, "selector": STRING}, ["command_id"])),
    "commit_file": ("Request a local file-scoped checkpoint on this task branch. The harness owns Git.", obj({"path": STRING, "message": STRING})),
    "submit_result": ("Finish this writer session with a structured result.", RESULT),
    "submit_review": ("Finish this independent review session.", REVIEW),
}


class Registry:
    def __init__(self, jail, checks, git, reviewer=False, benchmarker=None):
        self.jail, self.checks, self.git, self.reviewer = jail, checks, git, reviewer
        self.benchmarker = benchmarker
        self.names = ["read_file", "run_cmd", "submit_review"] if reviewer else ["read_file", "write_file", "run_cmd", "commit_file", "submit_result"]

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
        if name == "submit_review" and arguments["verdict"] == "approve" and arguments["issues"]:
            raise ValueError("approval cannot contain unresolved issues")
        return arguments
