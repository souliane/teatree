"""A run's pod mounts its own ticket's folder and the clones behind it, and nothing of another ticket."""

from pathlib import Path

import pytest

from teatree.agent_sandbox.eval_slot import SHARED_SCRATCH
from teatree.agent_sandbox.own_places import FROM_A_CLONE, TICKETS, OwnPlaces
from tests._git_repo import make_git_repo, run_git

OVERLAY = f"{TICKETS}/overlay"


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path.resolve() / "workspace"
    for clone in ("acme/shop", "acme/api"):
        repo = make_git_repo(root / clone)
        run_git(repo, "commit", "-q", "--allow-empty", "-m", "start")
    for ticket in ("12-cart", "13-stock"):
        (root / OVERLAY / ticket).mkdir(parents=True)
        for clone in ("shop", "api"):
            checkout = root / OVERLAY / ticket / clone
            run_git(root / "acme" / clone, "worktree", "add", "-q", "-b", ticket, str(checkout))
    return root


def _given(root: Path, cwd: Path) -> dict[str, bool]:
    """Each folder the run is given, and whether it may write there."""
    mounts = OwnPlaces(root, cwd).mounts()
    assert all(mount["mountPath"] == str(root.parent / str(mount["subPath"])) for mount in mounts)
    return {str(mount["subPath"]).removeprefix("workspace/"): not mount.get("readOnly", False) for mount in mounts}


def test_a_run_is_given_its_tickets_folder_and_the_clones_behind_it(workspace: Path) -> None:
    given = _given(workspace, workspace / OVERLAY / "12-cart" / "shop")

    assert given == {
        f"{OVERLAY}/12-cart": True,
        "acme/shop": False,
        "acme/shop/.git": True,
        "acme/api": False,
        "acme/api/.git": True,
    }


def test_the_name_of_the_folder_the_volume_is_shown_at_does_not_matter(tmp_path: Path) -> None:
    root = tmp_path.resolve() / "elsewhere"
    checkout = make_git_repo(root / "repo")

    mounts = OwnPlaces(root, checkout).mounts()

    assert {str(mount["mountPath"]): str(mount["subPath"]) for mount in mounts} == {
        str(checkout): "workspace/repo",
        str(root / TICKETS / FROM_A_CLONE / "repo"): f"workspace/{TICKETS}/{FROM_A_CLONE}/repo",
    }


def test_the_clones_a_run_may_write_are_named_so_the_worker_locks_what_they_register(workspace: Path) -> None:
    shop, api = workspace / "acme" / "shop", workspace / "acme" / "api"

    assert OwnPlaces(workspace, workspace / OVERLAY / "12-cart" / "shop").clones_handed_over() == {shop, api}
    assert OwnPlaces(workspace, shop).clones_handed_over() == {shop}
    assert OwnPlaces(workspace, workspace).clones_handed_over() == set()


def test_a_run_in_a_folder_of_its_checkout_is_given_the_same(workspace: Path) -> None:
    checkout = workspace / OVERLAY / "12-cart" / "shop"
    (checkout / "src").mkdir()

    assert _given(workspace, checkout / "src") == _given(workspace, checkout)


def test_a_clone_that_never_registered_the_checkout_is_not_given(workspace: Path) -> None:
    private = make_git_repo(workspace / "acme" / "private")
    ticket = workspace / OVERLAY / "12-cart"
    (ticket / "extra").mkdir()
    (ticket / "extra" / ".git").write_text(f"gitdir: {private}/.git/worktrees/x\n", encoding="utf-8")
    elsewhere = workspace / OVERLAY / "13-stock" / "api" / ".git"
    (ticket / "shop" / ".git").write_text(elsewhere.read_text(encoding="utf-8"), encoding="utf-8")

    given = _given(workspace, ticket / "shop")

    assert set(given) == {f"{OVERLAY}/12-cart", "acme/api", "acme/api/.git"}


def test_a_run_that_starts_in_a_clone_is_given_that_clone_and_a_folder_for_its_worktrees(workspace: Path) -> None:
    assert _given(workspace, workspace / "acme" / "shop") == {
        "acme/shop": True,
        f"{TICKETS}/{FROM_A_CLONE}/shop": True,
    }


def test_a_plan_reads_every_clone_its_ticket_may_change(workspace: Path) -> None:
    shop, api = workspace / "acme" / "shop", workspace / "acme" / "api"
    mounts = OwnPlaces(workspace, shop, (shop, api)).mounts()

    assert {str(mount["subPath"]): mount.get("readOnly", False) for mount in mounts} == {
        "workspace/acme/shop": False,
        "workspace/acme/api": True,
        f"workspace/{TICKETS}/{FROM_A_CLONE}/shop": False,
    }


def test_a_run_that_starts_in_no_folder_of_the_workspace_is_given_none_of_it(workspace: Path, tmp_path: Path) -> None:
    assert OwnPlaces(workspace, tmp_path.resolve()).mounts() == []
    assert OwnPlaces(workspace, workspace).mounts() == []


@pytest.mark.parametrize("place", ["", TICKETS, OVERLAY])
def test_a_run_that_starts_above_every_ticket_starts_and_is_given_none_of_them(workspace: Path, place: str) -> None:
    assert OwnPlaces(workspace, workspace / place).mounts() == []


def test_the_tickets_folder_is_the_one_the_evals_scratch_lies_in() -> None:
    assert SHARED_SCRATCH[0] == TICKETS
