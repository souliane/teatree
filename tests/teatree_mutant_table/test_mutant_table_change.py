from pathlib import Path

import pytest

from teatree.mutant_table.change import ChangeError, ChangeSet
from tests._mutant_table_kit import commit, feature_branch, git

_BASE_TESTS = "def test_kept():\n    assert 1\n\n\ndef test_edited():\n    assert 2\n"
_SOURCE = "def f() -> int:\n    return 1\n"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return feature_branch(tmp_path, {"tests/test_a.py": _BASE_TESTS, "src/pkg/mod.py": _SOURCE})


def test_it_reads_added_and_changed_tests_with_their_class_qualified_node_ids(repo: Path) -> None:
    edited = (
        _BASE_TESTS.replace("assert 2", "assert 3") + "\n\nclass TestK:\n    def test_new(self):\n        assert 4\n"
    )
    head = commit(repo, {"tests/test_a.py": edited}, "edit")

    change = ChangeSet.read(repo)

    assert change.head == head
    assert sorted(change.added) == ["tests/test_a.py::TestK::test_new", "tests/test_a.py::test_edited"]
    assert sorted(change.pool) == [
        "tests/test_a.py::TestK::test_new",
        "tests/test_a.py::test_edited",
        "tests/test_a.py::test_kept",
    ]
    assert change.pool_files == ("tests/test_a.py",)


def test_editing_a_test_changes_its_fingerprint_and_leaving_it_does_not(repo: Path) -> None:
    touched = _BASE_TESTS + "\n\ndef test_new():\n    assert 4\n"
    commit(repo, {"tests/test_a.py": touched}, "touch")
    before = ChangeSet.read(repo).pool
    commit(repo, {"tests/test_a.py": touched.replace("assert 2", "assert 3")}, "edit")

    after = ChangeSet.read(repo).pool

    assert after["tests/test_a.py::test_kept"] == before["tests/test_a.py::test_kept"]
    assert after["tests/test_a.py::test_edited"] != before["tests/test_a.py::test_edited"]


def test_it_separates_source_files_from_migrations(repo: Path) -> None:
    commit(
        repo,
        {
            "src/pkg/mod.py": _SOURCE.replace("1", "2"),
            "src/pkg/migrations/0001_x.py": "x = 1\n",
            "README.md": "text\n",
        },
        "mixed",
    )

    change = ChangeSet.read(repo)

    assert change.source_files == ("src/pkg/mod.py",)
    assert change.added == {}
    assert set(change.blobs) == {"src/pkg/mod.py"}


def test_a_repo_with_no_default_branch_ref_fails_loud(tmp_path: Path) -> None:
    git(tmp_path, "init", "-b", "main")
    commit(tmp_path, {"tests/test_a.py": _BASE_TESTS}, "base")

    with pytest.raises(ChangeError, match="no default branch ref"):
        ChangeSet.read(tmp_path)
