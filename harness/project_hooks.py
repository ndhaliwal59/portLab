"""Fixed PEP 517 hook entrypoint, executed only inside the project sandbox.

Use the PyPA hook caller bundled in the pinned pip 24.2 tool environment.
Backend imports execute in a *different*, dependency-isolated interpreter.
"""
import json
from pathlib import Path
import sys

from pip._vendor.pyproject_hooks import BuildBackendHookCaller


def main():
    source, backend, python, hook, output = sys.argv[1:]
    caller = BuildBackendHookCaller(source, backend, python_executable=python)
    destination = Path(output)
    if hook == "requirements":
        value = caller.get_requires_for_build_wheel({})
    elif hook == "metadata":
        directory = destination.parent / "metadata"
        directory.mkdir(exist_ok=True)
        name = caller.prepare_metadata_for_build_wheel(str(directory), {}, _allow_fallback=True)
        metadata = (directory / name / "METADATA").resolve()
        if not metadata.is_relative_to(directory.resolve()) or not metadata.is_file():
            raise ValueError("backend returned an invalid metadata path")
        value = {"metadata": metadata.read_text()}
    else:
        raise ValueError("unknown named build hook")
    destination.write_text(json.dumps(value))


if __name__ == "__main__":
    main()
