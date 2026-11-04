"""Trusted local-only Git operations; no model-provided commands."""
from __future__ import annotations
from pathlib import Path
import re
import subprocess
from .runtime import clean_env


class Git:
    def __init__(self, root: Path):
        self.root = root

    def _run(self, *args):
        # Disable repository hooks and credential helpers for every operation.
        return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
                                        "-c", "user.name=PortLab Harness", "-c", "user.email=portlab@localhost", *args],
                                       cwd=self.root, env=clean_env(self.root), text=True, stderr=subprocess.STDOUT).strip()

    def clean(self):
        return not self._run("status", "--porcelain")

    def head(self):
        return self._run("rev-parse", "HEAD")

    def create_task(self, run_id):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", run_id):
            raise ValueError("invalid run ID")
        if not self.clean():
            raise RuntimeError("commit local project changes before creating a task")
        base = self.head()
        path = self.root / ".tasks" / run_id
        path.parent.mkdir(exist_ok=True)
        self._run("worktree", "add", "-b", f"port/{run_id}", str(path), base)
        return path, base

    def checkpoint(self, path, message):
        if not isinstance(message, str) or not message.strip() or len(message) > 500:
            raise ValueError("commit message must contain 1–500 characters")
        changed = self._run("status", "--porcelain", "--", path)
        if not changed:
            return {"sha": self.head(), "path": path, "unchanged": True}
        self._run("add", "--", path)
        self._run("commit", "--only", "-m", message, "--", path)
        return {"sha": self.head(), "path": path, "unchanged": False}

    def changed(self, base):
        tracked = self._run("diff", "--name-only", base).splitlines()
        untracked = self._run("ls-files", "--others", "--exclude-standard").splitlines()
        return sorted(set(tracked + untracked))

    def commit_outputs(self, paths, message):
        for path in paths:
            self.checkpoint(path, message)

    def accept(self, task_git, base, run_id):
        if self.head() != base or not self.clean():
            raise RuntimeError("integration checkout changed; acceptance requires manual reconciliation")
        branch = f"port/{run_id}"
        # --squash stages the aggregate diff; it does not rewrite checkpoint history.
        self._run("merge", "--squash", branch)
        self._run("commit", "-m", f"Port module ({run_id})")
        return self.head()
