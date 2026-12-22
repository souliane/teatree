"""The front door asked about a checkout path: a HEAD it cannot read is never a removable checkout."""

from pathlib import Path

import pytest

from teatree.core.work_disposition.surface import Witnesses, assess_checkout
from teatree.core.work_disposition.verdict import Verdict
from tests._git_repo import run_git
from tests.teatree_core.work_disposition._repos import FailingGitRead, Scene

_OFFLINE = Witnesses(forge=False, task_store=False)


@pytest.fixture
def dirty_merged_checkout(tmp_path: Path) -> Path:
    scene = Scene(tmp_path / "scene")
    scene.branch("feat/merged", {"m.txt": "m\n"})
    run_git(scene.work, "merge", "-q", "--no-ff", "-m", "merge", "feat/merged")
    scene.publish_main()
    checkout = tmp_path / "checkout"
    run_git(scene.work, "worktree", "add", "-q", str(checkout), "feat/merged")
    (checkout / "unsaved.txt").write_text("work that exists nowhere else\n", encoding="utf-8")
    return checkout


def test_a_dirty_checkout_of_a_merged_branch_is_kept(dirty_merged_checkout: Path) -> None:
    disposition = assess_checkout(str(dirty_merged_checkout), target="origin/main", witnesses=_OFFLINE)

    assert not disposition.safe_to_remove


def test_an_unreadable_branch_name_is_unknown_never_a_detached_commit(
    dirty_merged_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    FailingGitRead(monkeypatch, ("symbolic-ref",))

    disposition = assess_checkout(str(dirty_merged_checkout), target="origin/main", witnesses=_OFFLINE)

    assert disposition.verdict is Verdict.UNKNOWN
    assert not disposition.safe_to_remove


def test_a_dirty_detached_checkout_of_a_landed_commit_is_kept(tmp_path: Path) -> None:
    scene = Scene(tmp_path / "scene")
    checkout = tmp_path / "detached"
    run_git(scene.work, "worktree", "add", "-q", "--detach", str(checkout), "origin/main")
    (checkout / "unsaved.txt").write_text("work that exists nowhere else\n", encoding="utf-8")

    disposition = assess_checkout(str(checkout), target="origin/main", witnesses=_OFFLINE)

    assert not disposition.safe_to_remove
