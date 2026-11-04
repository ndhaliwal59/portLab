import asyncio
import json
from pathlib import Path
import subprocess
import pytest
from harness.config import load_config
from harness.git import Git
from harness.llm import FakeClient, fake_response
from harness.sandbox import Jail
from harness.store import Store
from harness.task import Task
from harness.tools import Registry
from harness import workflow


@pytest.fixture
def task_context(tmp_path, monkeypatch):
    repository = tmp_path / "repo"
    repository.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repository)], check=True, capture_output=True)
    (repository / ".gitignore").write_text(".tasks/\nruns/\n")
    (repository / "output.py").write_text("original\n")
    (repository / "PORTING.md").write_text("guide\n")
    prompts = repository / "harness/prompts"
    prompts.mkdir(parents=True)
    for role in ("porter", "fixer", "reviewer"):
        (prompts / f"{role}.md").write_text(role)
    git = Git(repository)
    git._run("add", ".")
    git._run("commit", "-m", "base")
    root, base = git.create_task("fixture")
    bundle = root / "runs/bundle"
    bundle.mkdir(parents=True)
    (bundle / "source.py").write_text("original\n")
    (bundle / "api.json").write_text("{}")
    task = Task("fixture", "fixture", root, base, ["output.py"], [], [], "fixture", "output.py", "output.py")
    store = Store(repository / "runs")
    store.create(task.id, task.metadata())
    store.event(task.id, "stage", {"phase": "writer", "round": 0, "feedback": ""})
    monkeypatch.setattr(workflow, "ROOT", repository)
    yield task, store, repository
    store.close()


class PassingVerifier:
    def __init__(self, task, checks):
        pass
    def run(self):
        return {"passed": True, "steps": []}


def registry(task, config, reviewer=False):
    return Registry(Jail(task.root, ["output.py", "runs/bundle"], [] if reviewer else task.outputs), None, Git(task.root), reviewer)


def done():
    return {"status": "done", "files_changed": ["output.py"], "deviations": [], "blockers": [], "notes": "finished"}


def writer(value, suffix=""):
    return fake_response(("write" + suffix, "write_file", {"path": "output.py", "content": value}),
                         ("commit" + suffix, "commit_file", {"path": "output.py", "message": "checkpoint"}),
                         ("submit" + suffix, "submit_result", done()), text="WRITER_PRIVATE_REASONING")


def test_squash_acceptance_preserves_checkpoints_and_review_is_fresh(task_context):
    task, store, repository = task_context
    client = FakeClient([writer("ported\n"), fake_response(("review", "submit_review", {"verdict": "approve", "issues": []}))])
    result = asyncio.run(workflow.execute_task(task, client, store, load_config(), registry, PassingVerifier))
    assert result["state"] == "accepted"
    assert (repository / "output.py").read_text() == "ported\n"
    integration = Git(repository)
    checkpoint = Git(task.root).head()
    assert integration._run("rev-list", "--count", "main") == "2"
    assert integration._run("rev-parse", "port/fixture") == checkpoint
    assert integration._run("rev-list", "--count", "port/fixture") == "2"
    assert integration.head() != checkpoint
    review_request = client.requests[1]
    assert "WRITER_PRIVATE_REASONING" not in json.dumps(review_request)
    assert {t["name"] for t in review_request["tools"]} == {"read_file", "run_cmd", "submit_review"}
    assert len(store.events(task.id, "usage")) == 2
    # Completed workflow resume performs neither calls nor another acceptance.
    again = asyncio.run(workflow.execute_task(task, FakeClient([]), store, load_config(), registry, PassingVerifier))
    assert again["state"] == "accepted" and integration._run("rev-list", "--count", "main") == "2"


def test_review_findings_get_a_fix_and_fresh_review(task_context):
    task, store, _ = task_context
    changes = {"verdict": "changes_required", "issues": [{"severity": "high", "location": "output.py:1", "description": "FIX_THIS"}]}
    client = FakeClient([writer("first\n"), fake_response(("r1", "submit_review", changes)), writer("fixed\n", "2"),
                         fake_response(("r2", "submit_review", {"verdict": "approve", "issues": []}))])
    result = asyncio.run(workflow.execute_task(task, client, store, load_config(), registry, PassingVerifier))
    assert result["state"] == "accepted"
    assert "FIX_THIS" in json.dumps(client.requests[2])
    assert len(store.events(task.id, "verification")) == 2
    assert len(store.events(task.id, "review")) == 2


def test_verification_failure_exhausts_fix_rounds_without_acceptance(task_context):
    task, store, repository = task_context
    class Fails(PassingVerifier):
        def run(self):
            return {"passed": False, "error": "compiler failed"}
    client = FakeClient([writer("x\n", str(i)) for i in range(3)])
    result = asyncio.run(workflow.execute_task(task, client, store, load_config(), registry, Fails))
    assert result["state"] == "failed"
    assert Git(repository).head() == task.base
    assert not store.events(task.id, "review")


def test_checkpoint_never_commits_other_staged_files(task_context):
    task, _, _ = task_context
    (task.root / "output.py").write_text("checkpoint\n")
    (task.root / "other").write_text("unrelated\n")
    git = Git(task.root)
    git._run("add", "other")
    before = git.head()
    receipt = git.checkpoint("output.py", "one file")
    assert git._run("diff", "--name-only", before, receipt["sha"]) == "output.py"
    assert git._run("diff", "--cached", "--name-only") == "other"


def test_resume_after_writer_checkpoint_skips_writer_api(task_context):
    task, store, _ = task_context
    class Interrupted(PassingVerifier):
        def run(self):
            raise RuntimeError("controller interrupted")
    with pytest.raises(RuntimeError, match="controller interrupted"):
        asyncio.run(workflow.execute_task(task, FakeClient([writer("ported\n")]), store, load_config(), registry, Interrupted))
    client = FakeClient([fake_response(("review", "submit_review", {"verdict": "approve", "issues": []}))])
    result = asyncio.run(workflow.execute_task(task, client, store, load_config(), registry, PassingVerifier))
    assert result["state"] == "accepted" and len(client.requests) == 1
    assert "WRITER_PRIVATE_REASONING" not in json.dumps(client.requests)


def test_squash_refuses_a_changed_integration_checkout(task_context):
    task, _, repository = task_context
    (task.root / "output.py").write_text("new\n")
    task_git = Git(task.root)
    task_git.checkpoint("output.py", "checkpoint")
    (repository / "output.py").write_text("concurrent\n")
    with pytest.raises(RuntimeError, match="integration checkout changed"):
        Git(repository).accept(task_git, task.base, task.id)
    assert Git(repository).head() == task.base
