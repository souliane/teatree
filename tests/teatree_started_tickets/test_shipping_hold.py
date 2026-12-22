"""A review that finds no diff to ship holds a ticket with no worktree row; it never ignores one."""

import datetime as dt
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.utils import timezone

from teatree.core.models import BotPing, Session, Task, Ticket
from teatree.core.models.task_phase_disposition import dispose_unshippable_review
from teatree.core.models.transition import TicketTransition
from teatree.core.notify_types import NotifyReason
from teatree.started_tickets import report
from teatree.started_tickets.intake import started_work_holds_intake
from teatree.started_tickets.shipping_hold import CHECKED_KEY, due_for_check
from teatree.started_tickets.sweep import sweep
from teatree.started_tickets.verdict import Context, Kind, classify
from tests._shipping_kit import OVERLAY, complete_review, forge, reviewed, row

if TYPE_CHECKING:
    from collections.abc import Callable


def _pending(ticket: Ticket) -> list[Task]:
    return list(ticket.tasks.filter(status=Task.Status.PENDING))


class TestAReviewOfATicketWithNoWorktreeRow(TestCase):
    def test_leaves_it_reviewed_and_held_instead_of_ignored(self) -> None:
        ticket = reviewed(1)

        with patch("teatree.core.review.shipping_hold_notice.notify_user"):
            complete_review(ticket)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert ticket.extra["shipping_hold"]["reason"] == "no worktree row"
        assert "no shippable diff" in ticket.extra["shipping_hold"]["skipped"]
        assert "shipping_skipped" not in ticket.extra
        assert _pending(ticket) == []

    def test_tells_the_owner_once_and_only_after_the_commit(self) -> None:
        ticket = reviewed(2)

        with patch("teatree.core.review.shipping_hold_notice.notify_user") as notify:
            with self.captureOnCommitCallbacks() as callbacks:
                complete_review(ticket)
            assert notify.call_count == 0
            for callback in callbacks:
                callback()
            with self.captureOnCommitCallbacks() as replay:
                dispose_unshippable_review(Ticket.objects.get(pk=ticket.pk))

        assert replay == []
        assert notify.call_count == 1
        assert notify.call_args.kwargs["idempotency_key"] == f"shipping-hold:{ticket.pk}"

    def test_a_notification_that_fails_never_breaks_the_review(self) -> None:
        ticket = reviewed(3)

        with (
            patch("teatree.core.review.shipping_hold_notice.notify_user", side_effect=RuntimeError("slack is down")),
            self.captureOnCommitCallbacks(execute=True),
        ):
            complete_review(ticket)

        assert Ticket.objects.get(pk=ticket.pk).state == Ticket.State.SELF_REVIEWED


class TestTheNoteForATicketWithNoWorktreeRowReachesTheOwner(TestCase):
    """Core routes an unregistered owner-escalation key to the pulled surface, where nobody reads it."""

    def _owner_transport(self) -> MagicMock:
        backend = MagicMock()
        backend.open_dm.return_value = "D0OWNER"
        backend.post_message.return_value = {"ok": True, "ts": "1800000000.000100"}
        backend.get_permalink.return_value = "https://acme.slack.example/archives/D0OWNER/p1800000000000100"
        self.enterContext(
            patch("teatree.core.notify.resolve_owner_dm_backend", return_value=(backend, NotifyReason.NONE))
        )
        self.enterContext(patch("teatree.core.notify.resolve_user_id", return_value="U0OWNER"))
        return backend

    def test_is_posted_to_the_owner_dm_and_not_recorded_on_the_pulled_surface(self) -> None:
        backend = self._owner_transport()
        ticket = reviewed(8)

        with self.captureOnCommitCallbacks(execute=True):
            complete_review(ticket)

        ping = BotPing.objects.get(idempotency_key=f"shipping-hold:{ticket.pk}")
        assert ping.status == BotPing.Status.SENT
        assert backend.post_message.call_count == 1
        assert ticket.issue_url in backend.post_message.call_args.kwargs["text"]


class TestAReviewOfATicketWhoseRowsHoldNothing(TestCase):
    def test_is_held_for_the_workspace_and_forge_check_and_tells_the_owner_nothing(self) -> None:
        ticket = reviewed(4)
        row(ticket)

        with (
            patch("teatree.core.review.shipping_hold_notice.notify_user") as notify,
            self.captureOnCommitCallbacks(execute=True),
        ):
            complete_review(ticket)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert ticket.extra["shipping_hold"]["reason"] == "awaiting the workspace and forge check"
        assert notify.call_count == 0


class TestAHeldTicket(TestCase):
    def _held(self, number: int) -> Ticket:
        ticket = reviewed(number)
        with patch("teatree.core.review.shipping_hold_notice.notify_user"):
            complete_review(ticket)
        return Ticket.objects.get(pk=ticket.pk)

    def test_is_waiting_so_the_sweep_queues_no_shipping_task_for_it(self) -> None:
        ticket = self._held(5)

        verdict = classify(ticket, Context.build())
        with forge():
            outcomes = [o for o in sweep() if o.ticket == ticket.pk]

        assert verdict is not None
        assert verdict.kind is Kind.WAITING
        assert "no worktree row" in verdict.reason
        assert [o.action for o in outcomes if o.kind == Kind.WAITING] == [f"none: {Kind.WAITING}"]
        assert _pending(ticket) == []

    def test_keeps_its_intake_slot_until_the_owner_or_the_settle_pass_disposes_of_it(self) -> None:
        self._held(6)

        assert "hold the 1 intake slot(s)" in started_work_holds_intake(OVERLAY, 1)


class TestAReviewedTicketThatIsNotHeld(TestCase):
    def test_is_still_owed_its_shipping_phase(self) -> None:
        ticket = reviewed(7, state=Ticket.State.SELF_REVIEWED)

        verdict = classify(ticket, Context.build())

        assert verdict is not None
        assert (verdict.kind, verdict.phase) == (Kind.IDLE, "shipping")


class TestTheDoctorLine(TestCase):
    @staticmethod
    def _busy(ticket: Ticket) -> Ticket:
        session = Session.objects.create(ticket=ticket, agent_id="testing")
        Task.objects.create(ticket=ticket, session=session, phase="testing", status=Task.Status.PENDING)
        return ticket

    def _lines(self) -> list[str]:
        lines: list[str] = []
        echo: Callable[[str], object] = lines.append
        assert report.doctor_check(echo) is True
        return lines

    def test_names_each_live_ticket_with_no_row_and_neither_a_ticket_with_a_row_nor_one_with_no_checkout_source(
        self,
    ) -> None:
        rowless = self._busy(reviewed(10, state=Ticket.State.CODED))
        with_row = self._busy(reviewed(11, state=Ticket.State.CODED))
        row(with_row)
        no_source = self._busy(reviewed(12, state=Ticket.State.CODED, url=""))

        text = "\n".join(self._lines())

        assert f"WARN  1 live ticket(s) have no worktree row: {rowless.issue_url}" in text
        assert with_row.issue_url not in text
        assert f"ticket {no_source.pk}" not in text

    def test_names_every_live_ticket_with_no_row_however_many_there_are(self) -> None:
        rowless = [self._busy(reviewed(30 + n, state=Ticket.State.CODED)) for n in range(6)]

        line = next(line for line in self._lines() if "have no worktree row" in line)

        assert line.startswith("WARN  6 live ticket(s) have no worktree row: ")
        assert all(ticket.issue_url in line for ticket in rowless)
        assert " …" not in line

    def test_names_every_ticket_held_after_its_review_however_many_there_are(self) -> None:
        held = [reviewed(40 + n) for n in range(6)]
        with patch("teatree.core.review.shipping_hold_notice.notify_user"):
            for ticket in held:
                complete_review(ticket)

        line = next(line for line in self._lines() if "held after their review" in line)

        assert line.startswith("WARN  6 ticket(s) held after their review: ")
        assert all(ticket.issue_url in line for ticket in held)
        assert " …" not in line

    def test_a_scan_that_cannot_read_the_tickets_is_unverified_and_never_a_crash(self) -> None:
        with patch("teatree.started_tickets.report.rowless_author_tickets", side_effect=RuntimeError("db down")):
            text = "\n".join(self._lines())

        assert "WARN  Worktree-row scan UNVERIFIED" in text


class TestThePlacementLinesSurviveAFailingIdleScan(TestCase):
    def _run(self) -> tuple[bool, str]:
        lines: list[str] = []
        echo: Callable[[str], object] = lines.append
        return report.doctor_check(echo), "\n".join(lines)

    def test_a_held_ticket_is_still_named_when_the_idle_scan_cannot_read_the_tickets(self) -> None:
        held = reviewed(20)
        with patch("teatree.core.review.shipping_hold_notice.notify_user"):
            complete_review(held)

        with patch("teatree.started_tickets.report.idle_summary", side_effect=RuntimeError("db down")):
            healthy, text = self._run()

        assert healthy is True
        assert "WARN  Started-ticket scan UNVERIFIED" in text
        assert f"held after their review: {held.issue_url}" in text

    def test_a_held_ticket_is_still_named_beside_an_alarming_idle_ticket(self) -> None:
        held = reviewed(21)
        with patch("teatree.core.review.shipping_hold_notice.notify_user"):
            complete_review(held)
        idle = reviewed(22, state=Ticket.State.WORK_STARTED)
        transition = TicketTransition.objects.create(ticket=idle, from_state="scoped", to_state=idle.state)
        idle_since = timezone.now() - report.ALERT_AFTER - dt.timedelta(hours=1)
        TicketTransition.objects.filter(pk=transition.pk).update(created_at=idle_since)

        healthy, text = self._run()

        assert healthy is False
        assert "FAIL  1 started ticket(s) idle without a reason" in text
        assert f"held after their review: {held.issue_url}" in text


class TestTheCheckInterval:
    def test_a_ticket_is_due_again_once_fifteen_minutes_have_passed_and_not_before(self) -> None:
        checked = dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.UTC)
        ticket = Ticket(extra={CHECKED_KEY: checked.isoformat()})

        due = {minutes: due_for_check(ticket, checked + dt.timedelta(minutes=minutes)) for minutes in (0, 14, 15, 16)}

        assert due == {0: False, 14: False, 15: True, 16: True}

    def test_a_ticket_that_was_never_checked_is_due(self) -> None:
        assert due_for_check(Ticket(extra={}), dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.UTC))
