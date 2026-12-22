"""``ShipExecutor`` honours the ticket's ``target_branch`` on BOTH of its seams.

A stacked ticket needs producer↔consumer parity: the branch-currency re-check must predict against the named
target, and the ``PullRequestSpec`` must carry it — otherwise the gate merges the integration branch into the
worktree and the PR is then opened against the repo default, with every commit of the integration branch in the diff.
"""

import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import PrOpenState
from teatree.core.models import Ticket, Worktree
from teatree.core.runners import ShipExecutor
from tests._branch_change import one_commit_branch
from tests.teatree_core.conftest import CommandOverlay

_MOCK_OVERLAY = {"test": CommandOverlay()}
_INTEGRATION = "chore/long-lived-integration"
_GIT = shutil.which("git") or "git"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        [_GIT, "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _seed_remote_with_integration_branch(tmp_path: Path) -> Path:
    """Bare remote carrying ``main`` and an ``_INTEGRATION`` branch that edits ``a.txt``."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.email", "t@e.st")  # privacy-scan:allow
    _git(seed, "config", "user.name", "Tester")
    (seed / "a.txt").write_text("base\n")
    _git(seed, "add", "a.txt")
    _git(seed, "commit", "-m", "initial")
    _git(seed, "checkout", "-b", _INTEGRATION)
    (seed / "a.txt").write_text("integration-change\n")
    _git(seed, "add", "a.txt")
    _git(seed, "commit", "-m", "integration: change a.txt")
    _git(seed, "checkout", "main")
    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(seed), str(bare))
    return bare


def _clone_with_conflicting_feature(tmp_path: Path) -> Path:
    """Clone whose ``feat-x`` conflicts with ``origin/<integration>`` but not ``origin/main``."""
    bare = _seed_remote_with_integration_branch(tmp_path)
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", str(bare), str(clone))
    _git(clone, "config", "user.email", "t@e.st")  # privacy-scan:allow
    _git(clone, "config", "user.name", "Tester")
    _git(clone, "checkout", "-b", "feat-x")
    (clone / "a.txt").write_text("feature-change\n")
    _git(clone, "add", "a.txt")
    _git(clone, "commit", "-m", "feat: change a.txt")
    _git(clone, "fetch", "origin")
    return clone


@pytest.mark.usefixtures("readable_ship_tree", "passed_change_checks")
class TestShipTargetsTheConfiguredBranch(TestCase):
    """The configured integration branch reaches both the currency gate and the spec."""

    @pytest.fixture(autouse=True)
    def _inject_tmp(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path

    def _ticket_on(self, clone: Path) -> Ticket:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/940")
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path=str(clone),
            branch="feat-x",
            extra={"worktree_path": str(clone)},
        )
        return ticket

    def _ship(self, ticket: Ticket, *, repo_slug: str = "souliane/teatree") -> tuple[object, MagicMock]:
        host = MagicMock()
        host.create_pr.return_value = {"web_url": f"https://github.com/{repo_slug}/pull/1"}
        host.current_user.return_value = "souliane"
        host.get_pr_open_state.return_value = PrOpenState.OPEN
        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY),
            patch("teatree.core.runners.ship.code_host_for_repo_from_overlay", return_value=host),
            patch("teatree.core.runners.ship.branch_is_landed", return_value=False),
            patch("teatree.core.runners.ship.push_branch"),
            one_commit_branch(("feat: x", "body")),
            patch("teatree.core.runners.ship.git.remote_slug", return_value=repo_slug),
            patch("teatree.core.runners.ship.git.config_value", return_value="souliane"),
        ):
            return ShipExecutor(ticket).run(), host

    def _plain_repo(self, name: str = "plain") -> Path:
        _git(self.tmp_path, "init", "-b", "main", name)
        return self.tmp_path / name

    def test_the_pr_spec_carries_the_ticket_target(self) -> None:
        clone = self._plain_repo()
        ticket = self._ticket_on(clone)
        ticket.extra = {"target_branch": {"souliane/teatree": _INTEGRATION}}
        ticket.save(update_fields=["extra"])

        with patch.object(ShipExecutor, "_check_branch_currency", return_value=None):
            _result, host = self._ship(ticket)

        (spec,) = host.create_pr.call_args.args
        assert spec.target_branch == _INTEGRATION

    def test_a_ticket_naming_no_target_leaves_the_forge_default_in_charge(self) -> None:
        clone = self._plain_repo()
        ticket = self._ticket_on(clone)

        with patch.object(ShipExecutor, "_check_branch_currency", return_value=None):
            _result, host = self._ship(ticket)

        (spec,) = host.create_pr.call_args.args
        assert spec.target_branch == ""

    def test_the_currency_recheck_predicts_against_the_ticket_target(self) -> None:
        # ``feat-x`` conflicts with the integration branch and NOT with ``main``:
        # a gate still comparing against ``origin/main`` pushes a conflicting branch.
        clone = _clone_with_conflicting_feature(self.tmp_path)
        ticket = self._ticket_on(clone)
        ticket.extra = {"target_branch": {"souliane/teatree": _INTEGRATION}}
        ticket.save(update_fields=["extra"])

        result, host = self._ship(ticket)

        assert result.ok is False
        assert "a.txt" in result.detail
        assert _INTEGRATION in result.detail
        host.create_pr.assert_not_called()

    def test_a_prefixed_ticket_override_is_remote_qualified_before_probing(self) -> None:
        # A bare ``release/1.2`` makes the fetch step ``git fetch release``, which
        # fails — and the gate then fails OPEN with no conflict probe at all.
        clone = _clone_with_conflicting_feature(self.tmp_path)
        ticket = self._ticket_on(clone)
        ticket.extra = {"target_branch": {"souliane/teatree": _INTEGRATION}}
        ticket.save(update_fields=["extra"])

        result, host = self._ship(ticket)

        assert result.ok is False
        assert "a.txt" in result.detail
        host.create_pr.assert_not_called()

    def test_multi_repo_ticket_opens_each_pr_against_only_that_repos_parent(self) -> None:
        repo_a = self._plain_repo("repo-a")
        repo_b = self._plain_repo("repo-b")
        ticket = Ticket.objects.create(
            overlay="test",
            issue_url="https://example.com/issues/940",
            repos=["repo-a", "repo-b"],
            extra={
                "target_branch": {
                    "acme/repo-a": "stack-a",
                    "acme/repo-b": "stack-b",
                }
            },
        )
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path=str(repo_a),
            branch="feat-a",
            extra={"worktree_path": str(repo_a)},
        )
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path=str(repo_b),
            branch="feat-b",
            extra={"worktree_path": str(repo_b)},
        )

        targets: list[str] = []
        for repo, slug in ((repo_a, "acme/repo-a"), (repo_b, "acme/repo-b")):
            branch = "feat-a" if slug.endswith("repo-a") else "feat-b"
            ticket.merge_extra(
                set_keys={
                    "ship_invoking_path": str(repo),
                    "ship_invoking_branch": branch,
                }
            )
            with patch.object(ShipExecutor, "_check_branch_currency", return_value=None):
                result, host = self._ship(ticket, repo_slug=slug)
            assert result.ok is True
            (spec,) = host.create_pr.call_args.args
            targets.append(spec.target_branch)

        assert targets == ["stack-a", "stack-b"]
