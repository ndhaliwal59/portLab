"""Trusted local-only Git operations; no model-provided commands."""
from __future__ import annotations
from pathlib import Path
import re
import subprocess
from .runtime import clean_env


class Git:
    def __init__(self, root: Path):
        self.root = root

    def _run(self, *args, input_text=None, strip=True, binary=False):
        # Disable repository hooks and credential helpers for every operation.
        output = subprocess.check_output(["git", "--literal-pathspecs", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
                                        "-c", "user.name=PortLab Harness", "-c", "user.email=portlab@localhost", *args],
                                       cwd=self.root, env=clean_env(self.root), text=not binary, input=input_text, stderr=subprocess.STDOUT)
        return output.strip() if strip else output

    def clean(self):
        return not self.pending_changes()

    def pending_changes(self):
        """Return every uncheckpointed path, including staged and untracked files."""
        records = iter(self._run("status", "--porcelain=v1", "-z",
                                 "--untracked-files=all", strip=False).split("\0"))
        paths = set()
        for record in records:
            if not record:
                continue
            paths.add(record[3:])
            if "R" in record[:2] or "C" in record[:2]:
                paths.add(next(records))
        return sorted(paths)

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
        tracked = self._run("diff", "--name-only", "--no-renames", "-z", base, strip=False).split("\0")
        untracked = self._run("ls-files", "--others", "--exclude-standard", "-z", strip=False).split("\0")
        return sorted((set(tracked) | set(untracked)) - {""})

    def diffstat(self, base):
        """Return A/M/D/R counts and line stats for ``base``..worktree.

        Both plumbing commands are read-only, NUL-delimited, and driven by
        arguments only; no model text ever reaches Git.
        """
        name_status = self._run("diff", "--name-status", "-z", base, strip=False)
        numstat = self._run("diff", "--numstat", "-z", base, strip=False)
        statuses = []
        tokens = iter(name_status.split("\0"))
        for token in tokens:
            if not token:
                continue
            letter = token[0]
            path = next(tokens, "")
            old = None
            if letter in {"R", "C"}:
                old, path = path, next(tokens, "")
            statuses.append((letter, path, old))
        counts = []
        tokens = iter(numstat.split("\0"))
        for token in tokens:
            if not token:
                continue
            parts = token.split("\t", 2)
            if len(parts) < 3:
                continue
            added, deleted, path = parts
            if not path and statuses and len(counts) < len(statuses):
                # A rename record emits an empty path then old and new paths.
                tokens.__next__()
                path = next(tokens, "")
            counts.append((path, added, deleted))
        files = []
        for index, (letter, path, old) in enumerate(statuses):
            added = deleted = "0"
            if index < len(counts):
                count_path, added, deleted = counts[index]
                if count_path and count_path != path and letter not in {"R", "C"}:
                    # Defensive: pair by path when Git's order differs.
                    match = next((row for row in counts if row[0] == path), None)
                    if match:
                        _path, added, deleted = match
            binary = added == "-" or deleted == "-"
            row = {"path": path, "status": {"R": "R", "C": "R"}.get(letter, letter),
                   "additions": 0 if binary else int(added or 0),
                   "deletions": 0 if binary else int(deleted or 0),
                   "binary": binary}
            if old:
                row["old_path"] = old
            files.append(row)
        files.sort(key=lambda row: row["path"])
        return {"files": files,
                "insertions": sum(row["additions"] for row in files),
                "deletions": sum(row["deletions"] for row in files)}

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

    def accept_project(self, task_git, base, run_id, paths):
        """Squash only the reviewed candidate outputs into a project integration checkout."""
        message = f"PortLab accept {run_id}"
        if not paths or any(Path(path).is_absolute() or ".." in Path(path).parts for path in paths):
            raise ValueError("project acceptance paths must be safe relative outputs")
        diff_args = ("diff", "--binary", "--full-index", "--no-renames")
        patch = task_git._run(*diff_args, base, "HEAD", "--", *paths, strip=False)
        if not patch.strip():
            raise RuntimeError("worker branch has no candidate delta to accept")
        if self.head() != base:
            matches = self._run("log", "--format=%H%x09%s", "--fixed-strings", "--grep", message)
            for match in matches.splitlines():
                sha, _, subject = match.partition("\t")
                if subject == message and self._run(*diff_args, base, sha, strip=False) == patch:
                    return sha
            raise RuntimeError("project integration checkout advanced; acceptance requires reconciliation")
        staged = self._run(*diff_args, "--cached", strip=False)
        if staged and staged != patch:
            raise RuntimeError("project acceptance requires an empty Git index or the reviewed patch")
        dirty = self._run("diff", "--name-only", "-z", strip=False).split("\0")
        untracked = self._run("ls-files", "--others", "--exclude-standard", "-z", strip=False).split("\0")
        unrelated = (set(dirty) | set(untracked)) - {"", "OPTIMIZING.md", "project.json", "guide-approval.json"}
        if unrelated:
            raise RuntimeError("project integration checkout has unrelated local changes")
        if not staged:
            self._run("apply", "--check", "--index", "-", input_text=patch)
            self._run("apply", "--index", "-", input_text=patch)
        self._run("commit", "-m", message)
        return self.head()

    def accept_performance(self, task_git, checkpoint, integration_base, run_id, outputs):
        """Squash only the optimization delta after the already accepted port."""
        if self.head() != integration_base or not self.clean():
            raise RuntimeError("integration checkout changed during performance continuation")
        changed = task_git._run("diff", "--name-only", checkpoint, "HEAD").splitlines()
        if not changed or set(changed) - set(outputs):
            raise ValueError("performance delta must contain only declared task outputs")
        for path in changed:
            # The task branch's old infrastructure is intentionally not merged.
            try:
                original = task_git._run("show", f"{checkpoint}:{path}", strip=False)
            except subprocess.CalledProcessError:
                original = None
            local = self.root / path
            if original is None:
                if local.exists():
                    raise RuntimeError(f"integration output differs: {path}")
            elif not local.is_file() or local.read_text() != original:
                raise RuntimeError(f"integration output differs: {path}")
        patch = task_git._run("diff", "--binary", "--full-index", checkpoint, "HEAD", "--", *outputs, strip=False)
        self._run("apply", "--check", "--index", "-", input_text=patch)
        self._run("apply", "--index", "-", input_text=patch)
        self._run("commit", "-m", f"Optimize module ({run_id})")
        return self.head()
