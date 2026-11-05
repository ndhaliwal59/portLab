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
    for role in ("porter", "fixer", "reviewer", "performance"):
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


class FakeBenchmarker:
    def __init__(self, task, checks, config):
        self.task = task

    def run(self):
        from harness.performance import source_fingerprint
        (self.task.root / "runs/bundle/verification.json").write_text('{"passed": true}')
        value = (self.task.root / "output.py").read_text().strip()
        speed = {"ported": 100, "slower": 150, "optimized": 50, "fixed": 40}.get(value, 100)
        return {"passed": value != "broken", "behavior": {"passed": value != "broken"},
                "fingerprint": source_fingerprint(self.task), "build_mode": "release", "machine": "same",
                "suite_hash": "suite", "benchmark_hash": "same", "settings": {"samples": 9}, "profile": [],
                "geomean_speedup": 100/speed, "bottlenecks": [],
                "cases": [{"name": "case", "native_samples_ns": [speed] * 9, "native_ns": speed,
                           "upstream_samples_ns": [100] * 9,
                           "upstream_ns": 100, "speedup": 100/speed, "ci95": [100/speed, 100/speed]}]}


def accepted_context(task_context, monkeypatch):
    from harness import performance_workflow as perf
    task, store, repository = task_context
    asyncio.run(workflow.execute_task(task, FakeClient([writer("ported\n"), fake_response(
        ("initial-review", "submit_review", {"verdict": "approve", "issues": []}))]), store, load_config(), registry, PassingVerifier))
    # A newer controller commit must survive performance delta acceptance.
    (repository / "controller.txt").write_text("new infrastructure\n")
    git = Git(repository)
    git._run("add", "controller.txt")
    git._run("commit", "-m", "controller upgrade")
    monkeypatch.setattr(perf, "ROOT", repository)
    return task, store, repository, perf


def test_performance_continues_same_run_and_accepts_only_delta(task_context, monkeypatch):
    task, store, repo, perf = accepted_context(task_context, monkeypatch)
    original_receipt = store.events(task.id, "accepted")[0]
    client = FakeClient([writer("optimized\n"), fake_response(("pr", "submit_review", {"verdict": "approve", "issues": []}))])
    result = asyncio.run(perf.optimize_task(task, client, store, load_config(), registry, FakeBenchmarker))
    assert result["state"] == "performance_accepted"
    assert (repo / "output.py").read_text() == "optimized\n"
    assert (repo / "controller.txt").read_text() == "new infrastructure\n"
    assert store.run(task.id)["state"] == "accepted"
    assert store.events(task.id, "accepted") == [original_receipt]
    assert len(store.events(task.id, "created")) == 1
    assert "WRITER_PRIVATE_REASONING" not in json.dumps(client.requests[-1])
    assert Git(task.root)._run("rev-list", "--count", "HEAD") == "3"
    no_calls = FakeClient([])
    again = asyncio.run(perf.optimize_task(task, no_calls, store, load_config(), registry, FakeBenchmarker))
    assert again["state"] == "performance_accepted" and not no_calls.requests
    assert len(store.events(task.id, "performance_accepted")) == 1


@pytest.mark.parametrize("first", ["slower", "broken"])
def test_performance_and_behavior_failures_feed_back_without_integrating(task_context, monkeypatch, first):
    task, store, repo, perf = accepted_context(task_context, monkeypatch)
    client = FakeClient([writer(first + "\n"), writer("optimized\n", "next"),
                         fake_response(("pr", "submit_review", {"verdict": "approve", "issues": []}))])
    outcome = asyncio.run(perf.optimize_task(task, client, store, load_config(), registry, FakeBenchmarker))
    assert outcome["state"] == "performance_accepted"
    assert (repo / "output.py").read_text() == "optimized\n"
    assert ("comparison" if first == "slower" else "behavior_failure") in json.dumps(client.requests[1])
    assert len(store.events(task.id, "performance_candidate")) == 2


def test_performance_resume_does_not_replay_optimizer(task_context, monkeypatch):
    task, store, _, perf = accepted_context(task_context, monkeypatch)
    class Interrupted(FakeBenchmarker):
        def run(self):
            if (self.task.root / "output.py").read_text() == "optimized\n":
                raise InterruptedError("interrupted measurement")
            return super().run()
    with pytest.raises(InterruptedError, match="interrupted measurement"):
        asyncio.run(perf.optimize_task(task, FakeClient([writer("optimized\n")]), store, load_config(), registry, Interrupted))
    client = FakeClient([fake_response(("pr", "submit_review", {"verdict": "approve", "issues": []}))])
    outcome = asyncio.run(perf.optimize_task(task, client, store, load_config(), registry, FakeBenchmarker))
    assert outcome["state"] == "performance_accepted" and len(client.requests) == 1


def test_performance_exhaustion_leaves_previous_port_intact(task_context, monkeypatch):
    task, store, repo, perf = accepted_context(task_context, monkeypatch)
    config = load_config()
    config["performance"]["max_rounds"] = 1
    before = Git(repo).head()
    outcome = asyncio.run(perf.optimize_task(task, FakeClient([writer("slower\n")]), store, config, registry, FakeBenchmarker))
    assert outcome["state"] == "performance_exhausted"
    assert Git(repo).head() == before and (repo / "output.py").read_text() == "ported\n"
    assert not store.events(task.id, "performance_accepted")


def test_performance_reviewer_findings_require_another_round(task_context, monkeypatch):
    task, store, repo, perf = accepted_context(task_context, monkeypatch)
    changes = {"verdict": "changes_required", "issues": [{"severity": "high", "location": "output.py:1", "description": "preserve custom protocols"}]}
    client = FakeClient([writer("optimized\n"), fake_response(("pr0", "submit_review", changes)),
                         writer("fixed\n", "next"), fake_response(("pr1", "submit_review", {"verdict": "approve", "issues": []}))])
    outcome = asyncio.run(perf.optimize_task(task, client, store, load_config(), registry, FakeBenchmarker))
    assert outcome["state"] == "performance_accepted"
    assert "preserve custom protocols" in json.dumps(client.requests[2])
    assert len(store.events(task.id, "performance_review")) == 2
    assert (repo / "output.py").read_text() == "fixed\n"


def test_performance_recovers_acceptance_with_lost_receipt(task_context, monkeypatch):
    task, store, repo, perf = accepted_context(task_context, monkeypatch)
    original_event = store.event
    def interrupted(run_id, kind, payload):
        if kind == "performance_accepted":
            raise RuntimeError("lost receipt")
        return original_event(run_id, kind, payload)
    monkeypatch.setattr(store, "event", interrupted)
    with pytest.raises(RuntimeError, match="lost receipt"):
        asyncio.run(perf.optimize_task(task, FakeClient([writer("optimized\n"), fake_response(
            ("pr", "submit_review", {"verdict": "approve", "issues": []}))]), store, load_config(), registry, FakeBenchmarker))
    accepted_head = Git(repo).head()
    monkeypatch.setattr(store, "event", original_event)
    client = FakeClient([])
    outcome = asyncio.run(perf.optimize_task(task, client, store, load_config(), registry, FakeBenchmarker))
    assert outcome["state"] == "performance_accepted" and not client.requests
    assert Git(repo).head() == accepted_head
    assert len(store.events(task.id, "performance_accepted")) == 1


def test_benchmark_worker_error_is_feedback_instead_of_restarting_port(task_context, monkeypatch):
    task, store, repo, perf = accepted_context(task_context, monkeypatch)
    class WorkerError(FakeBenchmarker):
        def run(self):
            if (self.task.root / "output.py").read_text() == "broken\n":
                raise ValueError("benchmark behavior differs: valid_str/cisco")
            return super().run()
    client = FakeClient([writer("broken\n"), writer("optimized\n", "next"),
                         fake_response(("pr", "submit_review", {"verdict": "approve", "issues": []}))])
    outcome = asyncio.run(perf.optimize_task(task, client, store, load_config(), registry, WorkerError))
    assert outcome["state"] == "performance_accepted"
    assert "valid_str/cisco" in json.dumps(client.requests[1])
    assert len(store.events(task.id, "created")) == 1
    assert (repo / "output.py").read_text() == "optimized\n"
