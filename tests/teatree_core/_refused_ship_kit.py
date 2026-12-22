"""A self-reviewed ticket with a real checkout whose change touches a page, on a machine that can serve none."""

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import TestCase

from teatree.core.backend_protocols import PrOpenState
from teatree.core.models import Session, Task, Ticket, Worktree
from tests._git_repo import run_git
from tests.factories import WorktreeFactory
from tests.teatree_core._self_review_helpers import author_ticket, completed_self_review
from tests.teatree_core.conftest import CommandOverlay
from tests.teatree_core.models._shared import _init_repo_with_branch

ISSUE = "https://github.com/acme/shop/issues/61"
PR_URL = "https://github.com/acme/shop/pull/62"
BRANCH = "61-feat-show-the-opening-hours"
PAGE = "src/shop/templates/shop/hours.html"
SHIP_GATES = "teatree.core.management.commands._ship.gates"


class PagesOverlay(CommandOverlay):
    """An overlay whose HTML changes ask for a look at the start page."""

    suite: dict[str, str] = {}  # noqa: RUF012 — one instance per test sets its own

    def visual_qa_targets(self, changed_files: list[str]) -> list[str]:
        return ["/"] if any(path.endswith(".html") for path in changed_files) else []

    def changes_runtime_frontend(self, changed_files: list[str]) -> bool:
        return bool(self.visual_qa_targets(changed_files))

    def get_e2e_config(self) -> dict[str, str]:
        return self.suite


def code_host() -> MagicMock:
    host = MagicMock()
    host.current_user.return_value = "tester"
    host.get_pr_open_state.return_value = PrOpenState.OPEN
    host.create_pr.return_value = {"web_url": PR_URL}
    return host


class RefusedShip(TestCase):
    def setUp(self) -> None:
        self.checkout = Path(self.enterContext(TemporaryDirectory())) / "shop"
        _init_repo_with_branch(self.checkout, branch=BRANCH, commits_ahead=0)
        page = self.checkout / PAGE
        page.parent.mkdir(parents=True)
        page.write_text("<p>Open from nine to five.</p>\n", encoding="utf-8")
        run_git(self.checkout, "add", PAGE)
        run_git(
            self.checkout, "commit", "-q", "-m", "feat: show the opening hours", "-m", "## What\nIt.\n\n## Why\nSo."
        )
        run_git(self.checkout, "remote", "add", "origin", "https://github.com/acme/shop.git")
        run_git(self.checkout, "update-ref", "refs/remotes/origin/main", "main")
        self.head = run_git(self.checkout, "rev-parse", "HEAD")
        self.ticket = author_ticket(state=Ticket.State.SELF_REVIEWED, issue_url=ISSUE)
        Ticket.objects.filter(pk=self.ticket.pk).update(overlay="test")
        self.ticket.refresh_from_db()
        self.worktree: Worktree = WorktreeFactory(
            ticket=self.ticket,
            overlay="test",
            repo_path="acme/shop",
            branch=BRANCH,
            extra={"worktree_path": str(self.checkout)},
        )
        self.session = self.ticket.find_phase_session() or Session.objects.create(ticket=self.ticket)
        for phase in ("testing", "reviewing", "retro"):
            self.session.visit_phase(phase)
        completed_self_review(self.ticket, "merge_safe", reviewed_sha=self.head)
        self.overlay = PagesOverlay()
        self.host = code_host()
        self.enterContext(self._machine_without_docker())

    @contextmanager
    def _machine_without_docker(self) -> Generator[None]:
        """Stub only what a ship reaches outside the checkout: the forge, the fetch, the push, and Docker's absence."""
        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value={"test": self.overlay}),
            patch(
                "teatree.utils.ports.run_allowed_to_fail", side_effect=FileNotFoundError(2, "No such file", "docker")
            ),
            patch(f"{SHIP_GATES}.require_current_branch", return_value={"error": None, "hint": None}),
            patch(f"{SHIP_GATES}.evaluate_ship_diff_gates", return_value=None),
            patch(f"{SHIP_GATES}.code_host_for_repo_from_overlay", return_value=self.host),
            patch("teatree.visual_qa.changed_files", return_value=[PAGE]),
            patch("teatree.core.runners.ship.code_host_for_repo_from_overlay", return_value=self.host),
            patch("teatree.core.runners.ship.branch_is_landed", return_value=False),
            patch("teatree.core.runners.ship.sha_conflicts_with_target", return_value=None),
            patch("teatree.core.runners.ship.push_branch") as self.push,
        ):
            self.push.return_value = MagicMock(ok=True, push_only_hold=None)
            yield

    def shipping_task(self) -> Task:
        task = Task.objects.create(ticket=self.ticket, session=self.session, phase="shipping")
        task.claim(claimed_by="loop-slot")
        return task

    def pr_create(self, **options: object) -> dict[str, object]:
        return cast("dict[str, object]", call_command("pr", "create", str(self.ticket.pk), sync=True, **options))

    def state(self) -> str:
        self.ticket.refresh_from_db()
        return str(self.ticket.state)

    def assert_nothing_opened(self) -> None:
        self.push.assert_not_called()
        self.host.create_pr.assert_not_called()
        assert (self.ticket.extra or {}).get("pr_urls") is None
