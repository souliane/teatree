"""A fact git could not read never reads as "nothing there": the work is kept and the caller says so.

Each case makes git really fail (a corrupt index, a remote that is gone, a clone that is gone) and
checks that nothing is removed, squashed or reported as saved.
"""

import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.core.cleanup.cleanup import _effective_target, _run_data_loss_guards, cleanup_worktree
from teatree.core.cleanup.removal_proof import RemovalRefusedError
from teatree.core.management.commands._workspace.cleanup import _prune_gone_worktree
from teatree.core.management.commands._workspace.finalize import _finalize_one, refuse_finalize_on_main_clone_default
from teatree.core.modelkit import checkout_tree
from teatree.core.models import Ticket, Worktree
from teatree.core.models.blocked_work import _saved_at
from teatree.core.worktree.venue_safe_registry import WorkPresence, unsalvageable_work_state
from teatree.session_guard.deny_list import _moves_a_default_ref
from teatree.utils import git
from teatree.utils.run import CommandFailedError
from tests.teatree_core.cleanup._shared import _run_git, corrupt_index, init_pushed_main, rev_parse


def _commit(work: Path, name: str) -> None:
    (work / name).write_text(f"{name}\n", encoding="utf-8")
    _run_git("add", name, cwd=work)
    _run_git("commit", "-q", "-m", f"add {name}", cwd=work)


def test_a_status_git_cannot_give_is_unknown_work_not_none(tmp_path: Path) -> None:
    work = init_pushed_main(tmp_path)
    (work / "base.txt").write_text("edited, never committed\n", encoding="utf-8")
    corrupt_index(work)

    assert unsalvageable_work_state(str(work)) is WorkPresence.UNKNOWN


def test_is_dirty_raises_on_a_corrupt_index(tmp_path: Path) -> None:
    work = init_pushed_main(tmp_path)
    corrupt_index(work)

    with pytest.raises(CommandFailedError):
        checkout_tree.is_dirty(work)


def test_a_fetch_from_a_remote_that_is_gone_raises(tmp_path: Path) -> None:
    work = init_pushed_main(tmp_path)
    shutil.rmtree(tmp_path / "remote.git")

    with pytest.raises(CommandFailedError):
        git.fetch(str(work), "origin")


def test_the_worktrees_of_a_folder_git_cannot_list_raise(tmp_path: Path) -> None:
    with pytest.raises(CommandFailedError):
        git.list_worktrees(str(tmp_path))


def test_a_gone_branch_ahead_of_a_default_other_than_main_is_kept(tmp_path: Path) -> None:
    work = init_pushed_main(tmp_path)
    _run_git("branch", "-m", "main", "trunk", cwd=work)
    _run_git("push", "-q", "origin", "trunk", cwd=work)
    _run_git("symbolic-ref", "HEAD", "refs/heads/trunk", cwd=tmp_path / "remote.git")
    _run_git("push", "-q", "origin", "--delete", "main", cwd=work)
    _run_git("fetch", "-q", "--prune", "origin", cwd=work)
    _run_git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk", cwd=work)
    checkout = tmp_path / "shop-cart"
    _run_git("worktree", "add", "-q", "-b", "cart-total", str(checkout), cwd=work)
    _commit(checkout, "cart.py")

    with (
        patch("teatree.core.management.commands._workspace.cleanup.match_worktree_by_path", return_value=None),
        patch("teatree.core.management.commands._workspace.cleanup.removal_refusal", return_value=""),
    ):
        outcome = _prune_gone_worktree(str(work), "cart-total", str(checkout), dry_run=True)

    assert outcome.startswith("SKIPPED 'cart-total': 1 commit(s) ahead of origin/trunk"), outcome


@pytest.mark.django_db
class TestRowsReadOnlyWhatGitSaid:
    def test_finalize_squashes_nothing_when_git_cannot_read_the_status(self, tmp_path: Path) -> None:
        work = init_pushed_main(tmp_path)
        _run_git("checkout", "-q", "-b", "cart-total", cwd=work)
        _commit(work, "cart.py")
        _commit(work, "total.py")
        head = rev_parse(work, "HEAD")
        corrupt_index(work)
        ticket = Ticket.objects.create(issue_url="https://shop.example/issues/12")
        row = Worktree.objects.create(ticket=ticket, repo_path=str(work), branch="cart-total", extra={})

        with patch("teatree.core.management.commands._workspace.finalize.adopt_factory_identity"):
            lines, failed = _finalize_one(row, message="", write=lambda _line: None)

        assert failed, lines
        assert rev_parse(work, "HEAD") == head, "the branch was squashed on a status git could not give"

    def test_a_checkout_git_cannot_read_is_not_reported_saved(self, tmp_path: Path) -> None:
        work = init_pushed_main(tmp_path)
        (work / "base.txt").write_text("edited, never committed\n", encoding="utf-8")
        corrupt_index(work)
        ticket = Ticket.objects.create(issue_url="https://shop.example/issues/13")

        assert _saved_at(str(work), ticket) == ""


def test_finalize_refuses_where_the_branch_cannot_be_read(tmp_path: Path) -> None:
    with pytest.raises(CommandFailedError):
        refuse_finalize_on_main_clone_default(str(tmp_path), "main")


def test_moving_head_where_the_branch_cannot_be_read_is_held(tmp_path: Path) -> None:
    assert _moves_a_default_ref("git update-ref HEAD 0123456789abcdef0123456789abcdef01234567", str(tmp_path))


@pytest.mark.django_db
class TestTeardown:
    @pytest.fixture(autouse=True)
    def _clone(self, tmp_path: Path) -> None:
        self.workspace = tmp_path / "workspace"
        self.workspace.mkdir()
        work = init_pushed_main(tmp_path)
        self.remote = tmp_path / "remote.git"
        self.clone = self.workspace / "shop"
        work.rename(self.clone)
        self.branch = "cart-total"
        self.checkout = self.workspace / "cart-total" / "shop"
        _run_git("worktree", "add", "-q", "-b", self.branch, str(self.checkout), cwd=self.clone)
        ticket = Ticket.objects.create(issue_url="https://shop.example/issues/14")
        self.row = Worktree.objects.create(
            overlay="test",
            ticket=ticket,
            repo_path="shop",
            branch=self.branch,
            extra={"worktree_path": str(self.checkout)},
        )

    def test_a_clone_that_is_gone_stops_the_teardown_and_keeps_the_row(self) -> None:
        (self.checkout / "notes.txt").write_text("the only copy\n", encoding="utf-8")
        shutil.rmtree(self.clone)

        with (
            patch("teatree.core.cleanup.cleanup.clone_root", return_value=self.workspace),
            patch("teatree.core.cleanup.cleanup.get_overlay_for_worktree"),
            patch("teatree.core.runners.worktree_start.docker_compose_down") as compose_down,
            pytest.raises(RemovalRefusedError, match="its clone"),
        ):
            cleanup_worktree(self.row, force=True, discard_unshipped_work=True)

        compose_down.assert_not_called()
        assert Worktree.objects.filter(pk=self.row.pk).exists()
        assert (self.checkout / "notes.txt").read_text(encoding="utf-8") == "the only copy\n"

    def test_the_unpushed_guard_refuses_when_the_remote_is_gone(self) -> None:
        _commit(self.checkout, "cart.py")
        _run_git("push", "-q", "origin", self.branch, cwd=self.checkout)
        shutil.rmtree(self.remote)
        target = _effective_target(str(self.clone), str(self.checkout), self.row)

        with pytest.raises(RuntimeError, match="did not answer"):
            _run_data_loss_guards(self.clone, self.row, target, force=False, strict_hygiene=False)
