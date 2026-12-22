"""A ticket marked merged while a pull request of its own is still open goes back to pr_opened."""

import contextlib
import io
from collections.abc import Generator
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from teatree.core.backend_protocols import PrOpenState
from teatree.core.models import PullRequest, Ticket
from teatree.loop.scanners import board_reconcile
from teatree.loop.scanners.board_reconcile import BoardReconcileScanner, reconcile_board
from teatree.loop.scanners.board_reconcile_report import BoardAction
from tests._overlay_hooks import StubOverlay

State = Ticket.State
_MR = "https://gitlab.com/acme/app/-/merge_requests/{iid}"


def _merged_ticket(n: int, *pull_request_states: str) -> Ticket:
    ticket = Ticket.objects.create(
        overlay="t3-teatree", state=State.MERGED, issue_url=f"https://gitlab.com/acme/app/-/issues/{n}"
    )
    for iid, state in enumerate(pull_request_states, start=n * 10):
        PullRequest.objects.create(
            ticket=ticket, overlay="t3-teatree", url=_MR.format(iid=iid), repo="acme/app", iid=str(iid), state=state
        )
    return ticket


class _Overlay(StubOverlay):
    def is_issue_done(self, issue_data: dict) -> bool:
        return issue_data.get("state") == "closed"


class _Host:
    def get_issue(self, issue_url: str) -> dict[str, object]:
        return {"state": "opened", "url": issue_url}


@contextlib.contextmanager
def _forge(states: dict[str, PrOpenState]) -> Generator[None]:
    with (
        patch.object(board_reconcile, "pr_open_state", lambda url: states.get(url, PrOpenState.UNKNOWN)),
        patch("teatree.core.overlay_loader.get_all_overlays", return_value={"t3-teatree": _Overlay()}),
        patch("teatree.backends.issue_reads.get_code_host_for_url", return_value=_Host()),
    ):
        yield


def _reopened(signals: list) -> list[int]:
    return [s.payload["ticket_id"] for s in signals if s.payload["action"] == BoardAction.REOPENED_UNMERGED]


class TestAMergedTicketWithALivePullRequestIsReopened(TestCase):
    def test_the_scanner_moves_it_to_pr_opened_once_and_leaves_a_finished_ticket(self) -> None:
        stranded = _merged_ticket(1046, PullRequest.State.MERGED, PullRequest.State.OPEN)
        finished = _merged_ticket(1050, PullRequest.State.MERGED)

        with _forge({_MR.format(iid=10461): PrOpenState.OPEN}):
            first = BoardReconcileScanner(overlay_name="t3-teatree").scan()
            second = BoardReconcileScanner(overlay_name="t3-teatree").scan()

        stranded.refresh_from_db()
        finished.refresh_from_db()
        assert (stranded.state, finished.state) == (State.PR_OPENED, State.MERGED)
        assert (_reopened(first), _reopened(second)) == ([stranded.pk], [])

    def test_a_row_the_forge_reports_merged_is_settled_and_does_not_reopen_the_ticket(self) -> None:
        stale = _merged_ticket(1046, PullRequest.State.MERGED, PullRequest.State.OPEN)

        with _forge({_MR.format(iid=10461): PrOpenState.MERGED}):
            signals = BoardReconcileScanner(overlay_name="t3-teatree").scan()

        stale.refresh_from_db()
        assert stale.state == State.MERGED
        assert _reopened(signals) == []

    def test_a_dry_run_plans_no_reopen_for_a_row_the_forge_reports_merged_and_writes_nothing(self) -> None:
        stale = _merged_ticket(1046, PullRequest.State.MERGED, PullRequest.State.OPEN)

        with _forge({_MR.format(iid=10461): PrOpenState.MERGED}):
            report = reconcile_board(dry_run=True)

        assert [t for t in report.transitions if t.action == BoardAction.REOPENED_UNMERGED] == []
        assert PullRequest.objects.get(url=_MR.format(iid=10461)).state == PullRequest.State.OPEN
        stale.refresh_from_db()
        assert stale.state == State.MERGED

    def test_the_render_pass_without_a_forge_read_changes_nothing(self) -> None:
        stranded = _merged_ticket(1046, PullRequest.State.MERGED, PullRequest.State.OPEN)

        reconcile_board(probe_forge=False)

        stranded.refresh_from_db()
        assert stranded.state == State.MERGED

    def test_the_admin_can_run_the_same_reconcile_on_one_ticket(self) -> None:
        stranded = _merged_ticket(1046, PullRequest.State.MERGED, PullRequest.State.OPEN)

        call_command("ticket", "transition", stranded.pk, "reconcile_unmerged", stdout=io.StringIO())

        stranded.refresh_from_db()
        assert stranded.state == State.PR_OPENED
