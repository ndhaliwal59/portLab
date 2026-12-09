import pytest

from harness.git import Git


@pytest.fixture
def repository(tmp_path):
    git = Git(tmp_path)
    git._run("init", "--initial-branch=port/test")
    (tmp_path / "source.rs").write_text("before")
    git.checkpoint("source.rs", "Initial source")
    return git


def test_pending_changes_includes_index_changes_hidden_by_worktree(repository):
    source = repository.root / "source.rs"
    source.write_text("staged")
    repository._run("add", "--", "source.rs")
    source.write_text("before")
    assert not repository._run("diff", "HEAD")
    assert repository.pending_changes() == ["source.rs"]
    assert not repository.clean()


def test_pending_changes_preserves_untracked_filenames(repository):
    names = ["nested/with spaces.rs", 'nested/with"quotes.rs', "nested/with\nnewline.rs"]
    (repository.root / "nested").mkdir()
    for name in names:
        (repository.root / name).write_text("new")
    assert repository.pending_changes() == sorted(names)


def test_pending_changes_includes_both_sides_of_a_rename(repository):
    repository._run("mv", "--", "source.rs", "renamed.rs")
    assert repository.pending_changes() == ["renamed.rs", "source.rs"]


def test_pending_changes_includes_deleted_files(repository):
    (repository.root / "source.rs").unlink()
    assert repository.pending_changes() == ["source.rs"]


def test_project_squash_preserves_deletions_and_worker_history(repository):
    (repository.root / ".gitignore").write_text(".tasks/\n")
    repository.checkpoint(".gitignore", "Ignore isolated worker worktrees")
    task_root, base = repository.create_task("delivery")
    task = Git(task_root)
    (task_root / "source.rs").unlink()
    deleted = task.checkpoint("source.rs", "Remove unused source")["sha"]
    (task_root / "replacement.rs").write_text("after")
    head = task.checkpoint("replacement.rs", "PortLab accept delivery")["sha"]
    paths = ["source.rs", "replacement.rs"]
    accepted = repository.accept_project(task, base, "delivery", paths)
    assert accepted != head
    assert repository.accept_project(task, base, "delivery", paths) == accepted
    assert not (repository.root / "source.rs").exists()
    assert (repository.root / "replacement.rs").read_text() == "after"
    assert task.head() == head
    assert task._run("rev-parse", "HEAD^") == deleted


def test_diffstat_reports_added_modified_deleted_renamed_and_binary(repository, tmp_path):
    root = repository.root
    (root / "deleted.rs").write_text("gone\n")
    (root / "modified.rs").write_text("one\n")
    (root / "binary.bin").write_bytes(b"\x00\x01")
    repository._run("add", "-A")
    repository._run("commit", "-qm", "base")
    base = repository.head()

    (root / "deleted.rs").unlink()
    (root / "modified.rs").write_text("one\ntwo\nthree\n")
    (root / "binary.bin").write_bytes(b"\x00\x02\x03")
    (root / "added.rs").write_text("new\n")
    repository._run("mv", "source.rs", "renamed.rs")
    repository._run("add", "-A")
    repository._run("commit", "-qm", "change")

    stat = repository.diffstat(base)
    rows = {row["path"]: row for row in stat["files"]}
    assert rows["added.rs"]["status"] == "A"
    assert rows["added.rs"]["additions"] == 1
    assert rows["deleted.rs"]["status"] == "D"
    assert rows["modified.rs"]["status"] == "M"
    assert rows["modified.rs"]["additions"] == 2
    assert rows["renamed.rs"]["status"] == "R"
    assert rows["renamed.rs"]["old_path"] == "source.rs"
    assert rows["binary.bin"]["binary"] is True
    assert stat["insertions"] == sum(row["additions"] for row in stat["files"])
    assert stat["deletions"] == sum(row["deletions"] for row in stat["files"])
