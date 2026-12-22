"""A closed forge issue, a sweep close and a bulk close never retire a ticket that is live.

The automatic retirements also wait out a hand delivery's lease; a close someone ordered does not.
"""

import contextlib
import logging
from collections.abc import Generator
from typing import Any
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.utils import timezone

from teatree.core.backend_protocols import IssueCloseReason, PrOpenState
from teatree.core.issue_hygiene import IssueClose, IssueWriteConflictError, close_with_rationale
from teatree.core.models import ConfigSetting, Session, Task, Ticket
from teatree.core.models.external_delivery import mark_external_delivery
from teatree.loop.mechanical import HANDLERS
from teatree.loop.scanners import board_reconcile
from teatree.loop.scanners.board_reconcile import reconcile_board
from teatree.loop.scanners.board_reconcile_report import BoardAction
from tests._expedite_kit import admin_expedite

_OVERLAY = "t3-teatree"
_REPO = "acme/widgets"
_ISSUE = f"https://gitlab.com/{_REPO}/-/issues/7"
_OTHER_ISSUE = f"https://gitlab.com/{_REPO}/-/issues/8"
_OWNER = "alice.example"
_CLOSED = {"state": "closed", "state_reason": "not_planned"}

_LIVE = {
    "expedited": {"state": Ticket.State.WORK_STARTED, "expedited": True},
    "a_pending_task": {"state": Ticket.State.WORK_STARTED, "task": True},
    "a_live_session": {"state": Ticket.State.WORK_STARTED, "session": True},
    "a_started_state": {"state": Ticket.State.PLAN_RECORDED},
}
live = pytest.mark.parametrize("kwargs", _LIVE.values(), ids=_LIVE.keys())


def _ticket(url: str, *, state: str, expedited: bool = False, task: bool = False, session: bool = False) -> Ticket:
    ticket = Ticket.objects.create(overlay=_OVERLAY, state=state, issue_url=url)
    if expedited:
        admin_expedite(ticket)
    if task or session:
        opened = Session.objects.create(ticket=ticket, agent_id="coding", ended_at=None if session else timezone.now())
        if task:
            Task.objects.create(ticket=ticket, session=opened, phase="coding", status=Task.Status.PENDING)
    return ticket


def _hand_delivered(url: str) -> Ticket:
    ticket = _ticket(url, state=Ticket.State.WORK_STARTED)
    mark_external_delivery(ticket)
    return ticket


def _lapse_the_lease(ticket: Ticket) -> None:
    mark_external_delivery(ticket, lease_seconds=-1)


def _waits_for_the_lease(said: str) -> bool:
    return "waits for its hand delivery's lease (until " in said and "needs nothing" in said and "by hand" not in said


class _ClosedIssueHost:
    def get_issue(self, issue_url: str) -> dict[str, str]:
        return {**_CLOSED, "web_url": issue_url}


@contextlib.contextmanager
def _the_forge_says_closed() -> Generator[None]:
    with (
        patch.object(board_reconcile, "pr_open_state", lambda _url: PrOpenState.UNKNOWN),
        patch("teatree.backends.issue_reads.get_code_host_for_url", return_value=_ClosedIssueHost()),
    ):
        yield


class _Forge:
    def __init__(self) -> None:
        self.writes: list[str] = []
        self.closes: list[IssueCloseReason] = []
        self.description = ""

    def get_issue(self, issue_url: str) -> dict[str, Any]:
        return {
            "web_url": issue_url,
            "description": self.description,
            "state": "opened",
            "author": {"username": _OWNER},
        }

    def current_user(self) -> str:
        return _OWNER

    def repo_for_issue_url(self, issue_url: str) -> str:
        return issue_url.removeprefix("https://gitlab.com/").split("/-/")[0]

    def update_issue(self, *, issue_url: str, body: str) -> dict[str, str]:
        self.writes.append(body)
        self.description = body
        return {"web_url": issue_url}

    def close_issue(self, *, issue_url: str, reason: IssueCloseReason) -> dict[str, str]:
        self.closes.append(reason)
        return {"web_url": issue_url, "state": "closed", "state_reason": reason.value}


def _close(forge: _Forge) -> None:
    ConfigSetting.objects.set_value("send_proxy_allowlist", [f"gitlab:{_REPO}"])
    with patch("teatree.core.issue_hygiene.route_forge_write", side_effect=lambda **kw: kw["text"]):
        close_with_rationale(
            host=forge, issue_url=_ISSUE, close=IssueClose("folded", IssueCloseReason.NOT_PLANNED, action="sweep")
        )


class TestLiveTicketRetirementGuard:
    @pytest.mark.django_db
    @live
    def test_the_board_keeps_a_live_ticket_behind_a_closed_issue_and_reports_why(self, kwargs: dict[str, Any]) -> None:
        ticket = _ticket(_ISSUE, **kwargs)

        with _the_forge_says_closed():
            report = reconcile_board()

        ticket.refresh_from_db()
        [refused] = report.refused
        assert ticket.state == kwargs["state"]
        assert (refused.ticket_id, refused.action, refused.applied) == (ticket.pk, BoardAction.REFUSED, False)
        assert "reopen the issue" in refused.error

    @pytest.mark.django_db
    def test_the_board_still_retires_an_idle_ticket_behind_a_closed_issue(self) -> None:
        ticket = _ticket(_ISSUE, state=Ticket.State.WORK_STARTED)

        with _the_forge_says_closed():
            report = reconcile_board()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED
        assert [t.action for t in report.applied] == [BoardAction.IGNORED_ISSUE_CLOSED]

    @pytest.mark.django_db
    @live
    def test_the_tick_keeps_a_live_ticket_behind_a_closed_issue_and_says_why(
        self, kwargs: dict[str, Any], caplog: pytest.LogCaptureFixture
    ) -> None:
        ticket = _ticket(_ISSUE, **kwargs)

        with caplog.at_level(logging.WARNING):
            HANDLERS["ticket_disposition"]({"ticket_id": ticket.pk, "reason": "issue_closed"})

        ticket.refresh_from_db()
        assert ticket.state == kwargs["state"]
        assert f"Kept ticket {ticket.pk}" in caplog.text
        assert "reopen the issue" in caplog.text

    @pytest.mark.django_db
    def test_the_tick_still_ignores_an_idle_ticket_behind_a_closed_issue(self) -> None:
        ticket = _ticket(_ISSUE, state=Ticket.State.WORK_STARTED)

        HANDLERS["ticket_disposition"]({"ticket_id": ticket.pk, "reason": "issue_closed"})

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED

    @pytest.mark.django_db
    @live
    def test_bulk_close_refuses_the_whole_batch_and_names_the_live_ticket(self, kwargs: dict[str, Any]) -> None:
        held = _ticket(_ISSUE, **kwargs)
        idle = _ticket(_OTHER_ISSUE, state=Ticket.State.WORK_STARTED)

        result = call_command("ticket", "bulk-close", "--ids", f"{idle.pk},{held.pk}")

        idle.refresh_from_db()
        held.refresh_from_db()
        assert result["refused"] is True
        assert f"{held.pk} (" in result["reason"]
        assert (idle.state, held.state) == (Ticket.State.WORK_STARTED, kwargs["state"])

    @pytest.mark.django_db
    def test_bulk_close_still_closes_idle_tickets(self) -> None:
        idle = _ticket(_ISSUE, state=Ticket.State.WORK_STARTED)

        result = call_command("ticket", "bulk-close", "--ids", str(idle.pk))

        idle.refresh_from_db()
        assert result["closed_ids"] == [idle.pk]
        assert idle.state == Ticket.State.IGNORED

    @pytest.mark.django_db
    @live
    def test_the_close_facade_refuses_an_issue_behind_a_live_ticket_before_writing(
        self, kwargs: dict[str, Any]
    ) -> None:
        ticket = _ticket(_ISSUE, **kwargs)
        forge = _Forge()

        with pytest.raises(IssueWriteConflictError, match=f"ticket {ticket.pk} "):
            _close(forge)

        assert (forge.writes, forge.closes) == ([], [])

    @pytest.mark.django_db
    def test_the_close_facade_finds_the_live_ticket_under_the_other_spelling_of_the_issue_url(self) -> None:
        ticket = _ticket(_ISSUE.replace("/-/issues/", "/-/work_items/"), state=Ticket.State.PLAN_RECORDED)
        forge = _Forge()

        with pytest.raises(IssueWriteConflictError, match=f"ticket {ticket.pk} "):
            _close(forge)

        assert (forge.writes, forge.closes) == ([], [])

    @pytest.mark.django_db
    def test_the_board_keeps_a_hand_delivered_ticket_until_its_lease_lapses(self) -> None:
        ticket = _hand_delivered(_ISSUE)

        with _the_forge_says_closed():
            kept = reconcile_board()
            _lapse_the_lease(ticket)
            retired = reconcile_board()

        ticket.refresh_from_db()
        [refused] = kept.refused
        assert refused.ticket_id == ticket.pk
        assert _waits_for_the_lease(refused.error)
        assert ([t.action for t in retired.applied], ticket.state) == (
            [BoardAction.IGNORED_ISSUE_CLOSED],
            Ticket.State.IGNORED,
        )

    @pytest.mark.django_db
    def test_the_tick_keeps_a_hand_delivered_ticket_until_its_lease_lapses(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        ticket = _hand_delivered(_ISSUE)
        disposition = {"ticket_id": ticket.pk, "reason": "issue_closed"}

        with caplog.at_level(logging.WARNING):
            HANDLERS["ticket_disposition"](disposition)
        ticket.refresh_from_db()
        kept = ticket.state
        _lapse_the_lease(ticket)
        HANDLERS["ticket_disposition"](disposition)

        ticket.refresh_from_db()
        assert (kept, ticket.state) == (Ticket.State.WORK_STARTED, Ticket.State.IGNORED)
        assert _waits_for_the_lease(caplog.text)

    @pytest.mark.django_db
    def test_a_hand_delivered_ticket_past_planning_names_the_hold_that_outlasts_the_lease(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        ticket = _ticket(_ISSUE, state=Ticket.State.PLAN_RECORDED)
        mark_external_delivery(ticket)

        with caplog.at_level(logging.WARNING):
            HANDLERS["ticket_disposition"]({"ticket_id": ticket.pk, "reason": "issue_closed"})

        assert f"is already {Ticket.State.PLAN_RECORDED}; reopen the issue or ignore the ticket by hand" in caplog.text

    @pytest.mark.django_db
    def test_an_ordered_bulk_close_closes_a_hand_delivered_ticket(self) -> None:
        ticket = _hand_delivered(_ISSUE)

        result = call_command("ticket", "bulk-close", "--ids", str(ticket.pk))

        ticket.refresh_from_db()
        assert (result["closed_ids"], ticket.state) == ([ticket.pk], Ticket.State.IGNORED)

    @pytest.mark.django_db
    def test_an_ordered_issue_close_closes_the_issue_of_a_hand_delivered_ticket(self) -> None:
        _hand_delivered(_ISSUE)
        forge = _Forge()

        _close(forge)

        assert forge.closes == [IssueCloseReason.NOT_PLANNED]

    @pytest.mark.django_db
    def test_the_close_facade_still_closes_an_issue_behind_an_idle_ticket(self) -> None:
        _ticket(_ISSUE, state=Ticket.State.WORK_STARTED)
        forge = _Forge()

        _close(forge)

        assert forge.closes == [IssueCloseReason.NOT_PLANNED]
