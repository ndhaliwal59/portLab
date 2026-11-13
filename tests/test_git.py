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
