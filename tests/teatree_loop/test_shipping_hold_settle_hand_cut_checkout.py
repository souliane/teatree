"""A held ticket with no checkout row is never retired while a checkout named for it holds work on no remote."""

import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.core.models import Ticket, Worktree
from teatree.loop.shipping_hold_settle import settle_held_tickets


class _Host:
    def list_unshipped_branches(self, *, repo: str, prefix: str) -> list[str]:
        _ = (repo, prefix)
        return []


def _git(path: Path, *args: str) -> None:
    executable = shutil.which("git")
    assert executable is not None
    subprocess.run(
        [executable, "-C", str(path), "-c", "user.email=t@example.com", "-c", "user.name=T", *args],
        check=True,
        capture_output=True,
    )


class TestARowlessTicketWithACheckoutOutsideTheCanonicalRoot(TestCase):
    def _settle(self, cut: Callable[[Path, Path], Path]) -> tuple[Ticket, str, Path]:
        ticket = Ticket.objects.create(
            overlay="test",
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.SELF_REVIEWED,
            issue_url="https://github.com/souliane/teatree/issues/46",
            extra={
                "shipping_hold": {
                    "reason": "no worktree row",
                    "skipped": "no shippable diff",
                    "held_at": timezone.now().isoformat(),
                    "checked_at": "",
                }
            },
        )
        with TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            canonical = workspace / "t3-teatree"
            canonical.mkdir()
            clone = workspace / "teatree"
            clone.mkdir()
            _git(clone, "init", "-b", "main")
            _git(clone, "commit", "--allow-empty", "-m", "base")
            _git(clone, "remote", "add", "origin", "https://github.com/souliane/teatree.git")
            checkout = cut(workspace, clone)
            _git(checkout, "commit", "--allow-empty", "-m", "fix: the verified change")
            other = Ticket.objects.create(overlay="test", issue_url="https://github.com/souliane/teatree/issues/1846")
            Worktree.objects.create(
                ticket=other,
                overlay="test",
                repo_path="billingapi",
                branch="1846-repin",
                extra={"worktree_path": str(clone)},
            )
            with (
                patch("teatree.core.worktree.ticket_checkouts.worktree_root", return_value=canonical),
                patch("teatree.loop.shipping_hold_evidence.get_overlay", return_value=object()),
                patch("teatree.loop.shipping_hold_evidence.get_code_host_for_url", return_value=_Host()),
            ):
                (result,) = settle_held_tickets()
        ticket.refresh_from_db()
        return ticket, result.action, checkout

    def test_a_detached_checkout_named_for_the_issue_keeps_it_held(self) -> None:
        def cut(workspace: Path, clone: Path) -> Path:
            _git(clone, "worktree", "add", "--detach", str(workspace / "teatree-wt-46"))
            return workspace / "teatree-wt-46"

        ticket, action, checkout = self._settle(cut)

        assert (action, ticket.state) == ("hold", Ticket.State.SELF_REVIEWED)
        assert str(checkout) in ticket.extra["shipping_hold"]["unshipped"]

    def test_a_checkout_on_a_branch_named_for_the_issue_keeps_it_held(self) -> None:
        def cut(workspace: Path, clone: Path) -> Path:
            _git(clone, "worktree", "add", "-b", "46-fix", str(workspace / "hotfix-dir"))
            return workspace / "hotfix-dir"

        ticket, action, checkout = self._settle(cut)

        assert (action, ticket.state) == ("hold", Ticket.State.SELF_REVIEWED)
        assert str(checkout) in ticket.extra["shipping_hold"]["unshipped"]
