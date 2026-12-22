"""A checkout teatree registers outlives a prune that cannot see it, and a lock somebody set by hand stays theirs."""

from pathlib import Path

import pytest

from teatree.utils.git_worktree import (
    keep_all_registered,
    keep_registered,
    removal_failure,
    worktree_add,
    worktree_add_at_ref,
    worktree_move,
    worktree_remove,
)
from teatree.utils.git_worktree_query import list_worktrees
from teatree.utils.run import CommandFailedError
from tests._git_repo import make_git_repo, run_git

BY_HAND = "demo on Friday"


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    return make_git_repo(tmp_path.resolve() / "shop")


def _ticket(clone: Path, name: str) -> Path:
    checkout = clone.parent / "tickets" / name / "shop"
    assert worktree_add(str(clone), str(checkout), name, start_point="main")
    return checkout


def _registered(clone: Path) -> set[Path]:
    return {record.path for record in list_worktrees(str(clone))} - {clone}


def _pruned_where_only_its_own_folder_is_seen(clone: Path, own: Path) -> None:
    """The clean-up of a run whose pod holds *own*'s ticket folder and no other one."""
    hidden = clone.parent / "hidden"
    others = [folder for folder in own.parent.parent.iterdir() if folder != own.parent]
    hidden.mkdir()
    for folder in others:
        folder.rename(hidden / folder.name)
    run_git(own, "worktree", "prune")
    for folder in others:
        (hidden / folder.name).rename(folder)


def test_a_prune_in_one_ticket_s_pod_keeps_the_checkout_of_another(clone: Path) -> None:
    cart, stock = _ticket(clone, "12-cart"), _ticket(clone, "13-stock")
    at_a_commit = clone.parent / "tickets" / "14-old" / "shop"
    assert worktree_add_at_ref(str(clone), str(at_a_commit), "main")

    _pruned_where_only_its_own_folder_is_seen(clone, cart)

    assert _registered(clone) == {cart, stock, at_a_commit}
    assert run_git(stock, "status", "--porcelain") == ""


def test_a_checkout_registered_without_a_lock_gets_it_before_the_clone_is_handed_over(clone: Path) -> None:
    cart, older = _ticket(clone, "12-cart"), clone.parent / "tickets" / "11-older" / "shop"
    run_git(clone, "worktree", "add", "-q", "-b", "11-older", str(older))

    keep_all_registered(str(clone))
    _pruned_where_only_its_own_folder_is_seen(clone, cart)

    assert _registered(clone) == {cart, older}


def test_teatree_moves_and_removes_a_checkout_it_locked(clone: Path) -> None:
    cart, stock = _ticket(clone, "12-cart"), _ticket(clone, "13-stock")
    moved = clone.parent / "tickets" / "12-basket"

    worktree_move(str(clone), str(cart), str(moved))
    assert worktree_remove(str(clone), str(stock))

    [record] = [record for record in list_worktrees(str(clone)) if record.path != clone]
    assert (record.path, record.kept, record.locked) == (moved, True, False)
    assert not stock.exists()


def test_a_lock_set_by_hand_refuses_both_and_is_named(clone: Path) -> None:
    theirs = clone.parent / "theirs"
    run_git(clone, "worktree", "add", "-q", "-b", "theirs", str(theirs))
    run_git(clone, "worktree", "lock", "--reason", BY_HAND, str(theirs))
    keep_registered(str(clone), str(theirs))
    keep_all_registered(str(clone))

    assert not worktree_remove(str(clone), str(theirs))
    with pytest.raises(CommandFailedError):
        worktree_move(str(clone), str(theirs), str(clone.parent / "elsewhere"))

    [record] = [record for record in list_worktrees(str(clone)) if record.path == theirs]
    assert (record.locked, record.kept, record.lock_reason) == (True, False, BY_HAND)
    assert theirs.is_dir()
    assert BY_HAND in removal_failure(str(clone), str(theirs))


def test_a_checkout_teatree_could_not_remove_stays_registered_and_locked(clone: Path) -> None:
    cart = _ticket(clone, "12-cart")
    (cart / ".git").unlink()

    assert not worktree_remove(str(clone), str(cart))

    [record] = [record for record in list_worktrees(str(clone)) if record.path == cart]
    assert record.kept


def test_a_clone_git_cannot_list_stops_nothing(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    keep_all_registered(str(tmp_path / "no-clone"))

    assert "were not locked" in caplog.text
