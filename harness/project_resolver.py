"""Pinned pip's binary resolver, with backend subprocesses forbidden.

--only-binary normally rejects sdists. The audit guard also prevents a direct
transitive reference from invoking build hooks in the credential-free resolver.
"""
import runpy
from pathlib import PurePath
import sys


def _platform_identity_probe(arguments):
    """Allow pip's fixed OS identity queries, while denying build commands."""
    if len(arguments) < 2:
        return False
    executable, command = arguments[:2]
    if not isinstance(command, (list, tuple)) or len(command) != 2:
        return False
    program = command[0]
    if not isinstance(program, str):
        return False
    name = PurePath(program).name
    expected_flag = {"lsb_release": "-a", "uname": "-rs"}.get(name)
    return (expected_flag is not None and command[1] == expected_flag and
            (not isinstance(executable, str) or PurePath(executable).name == name))


def forbid_build_processes(event, arguments):
    if event in {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.fork", "pty.spawn"}:
        if event == "subprocess.Popen" and _platform_identity_probe(arguments):
            return
        raise RuntimeError("project dependency resolution cannot launch build processes; provide binary wheel artifacts")


if __name__ == "__main__":
    if sys.argv[1:3] != ["pip", "download"]:
        raise SystemExit("only the named binary download operation is supported")
    sys.argv = sys.argv[1:]
    sys.addaudithook(forbid_build_processes)
    runpy.run_module("pip", run_name="__main__", alter_sys=True)
