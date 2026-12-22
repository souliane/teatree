"""The started-ticket scan finds a checkout cut under a factory branch, whose ticket directory sits under factory/."""

import subprocess
from pathlib import Path

import pytest

from teatree.started_tickets.issue_ref import IssueRef
from teatree.started_tickets.workspace import Workspace

REF = IssueRef("gitlab.com", "example-group/example-product", "625")
BRANCH = "factory/625-fix-first-title"


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    clone = tmp_path / "clone"
    clone.mkdir()
    _git("init", "-q", "-b", "main", cwd=clone)
    _git("-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "--allow-empty", "-m", "a", cwd=clone)
    _git("remote", "add", "origin", f"https://gitlab.com/{REF.slug}.git", cwd=clone)
    workspaces = tmp_path / "workspaces"
    _git("worktree", "add", "-q", "-b", BRANCH, str(workspaces / BRANCH / "example-product"), cwd=clone)
    monkeypatch.setattr("teatree.started_tickets.workspace.worktree_root", lambda **_: workspaces)
    return workspaces


def test_a_checkout_under_a_factory_branch_directory_is_scanned_and_belongs_to_its_ticket(root: Path) -> None:
    [checkout] = Workspace.scan("example").checkouts

    assert checkout.path == root / BRANCH / "example-product"
    assert checkout.branch == BRANCH
    assert checkout.may_belong_to(REF, recorded_branch="")
