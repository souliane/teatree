"""A worktree under live work is protected from every opportunistic reaper; an idle one is not."""

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from teatree.core.gates.reap_protection import (
    E2E_RECENT_MINUTES,
    ticket_in_use_reason,
    tickets_in_use,
    worktree_protects_against_reap,
)
from teatree.core.managers_session import SESSION_STALE_AFTER
from teatree.core.models import Session, Task, Ticket, Worktree
from teatree.core.models.external_delivery import mark_external_delivery


def _worktree(ticket_number: str) -> Worktree:
    ticket = Ticket.objects.create(overlay="t3-heavy", issue_url=f"https://example.com/t3-heavy/issues/{ticket_number}")
    return Worktree.objects.create(
        overlay="t3-heavy",
        ticket=ticket,
        repo_path="backend",
        branch=f"{ticket_number}-feat",
        state=Worktree.State.SERVICES_UP,
        db_name=f"wt_{ticket_number}",
    )


class TestAWorktreeUnderLiveWorkIsProtected(TestCase):
    def test_an_idle_worktree_is_not_protected(self) -> None:
        assert worktree_protects_against_reap(_worktree("300")) is None

    def test_a_pending_task_on_its_ticket_protects_it(self) -> None:
        wt = _worktree("301")
        session = Session.objects.create(overlay="t3-heavy", ticket=wt.ticket, ended_at=timezone.now())
        Task.objects.create(ticket=wt.ticket, session=session, status=Task.Status.PENDING)
        assert "live session or active/claimed task" in (worktree_protects_against_reap(wt) or "")

    def test_a_live_external_delivery_lease_protects_it_and_an_expired_one_does_not(self) -> None:
        live, expired = _worktree("302"), _worktree("303")
        mark_external_delivery(live.ticket)
        mark_external_delivery(expired.ticket, lease_seconds=-1)
        assert "external-delivery lease" in (worktree_protects_against_reap(live) or "")
        assert worktree_protects_against_reap(expired) is None

    def test_an_e2e_run_inside_the_window_protects_it_and_an_older_one_does_not(self) -> None:
        recent, stale = _worktree("304"), _worktree("305")
        recent.last_e2e_run = timezone.now() - timedelta(minutes=E2E_RECENT_MINUTES - 5)
        recent.save(update_fields=["last_e2e_run"])
        stale.last_e2e_run = timezone.now() - timedelta(minutes=E2E_RECENT_MINUTES + 5)
        stale.save(update_fields=["last_e2e_run"])
        assert "E2E" in (worktree_protects_against_reap(recent) or "")
        assert worktree_protects_against_reap(stale) is None

    def test_an_explicit_pin_protects_it(self) -> None:
        wt = _worktree("306")
        wt.extra = {"reaper_pinned": True}
        wt.save(update_fields=["extra"])
        assert "pinned" in (worktree_protects_against_reap(wt) or "")


class TestThePageWideRuleMatchesTheTicketRule(TestCase):
    def test_tickets_in_use_names_exactly_the_tickets_ticket_in_use_reason_holds(self) -> None:
        idle, live_session, stale_session, ended_session = (_worktree(str(n)).ticket for n in range(310, 314))
        pending_task, finished_task, leased, lapsed = (_worktree(str(n)).ticket for n in range(314, 318))
        Session.objects.create(overlay="t3-heavy", ticket=live_session)
        stale = Session.objects.create(overlay="t3-heavy", ticket=stale_session)
        Session.objects.filter(pk=stale.pk).update(started_at=timezone.now() - SESSION_STALE_AFTER - timedelta(hours=1))
        Session.objects.create(overlay="t3-heavy", ticket=ended_session, ended_at=timezone.now())
        for ticket, status in ((pending_task, Task.Status.PENDING), (finished_task, Task.Status.COMPLETED)):
            session = Session.objects.create(overlay="t3-heavy", ticket=ticket, ended_at=timezone.now())
            Task.objects.create(ticket=ticket, session=session, status=status)
        mark_external_delivery(leased)
        mark_external_delivery(lapsed, lease_seconds=-1)
        tickets = [idle, live_session, stale_session, ended_session, pending_task, finished_task, leased, lapsed]

        in_use = tickets_in_use([ticket.pk for ticket in tickets])

        assert in_use == {ticket.pk for ticket in tickets if ticket_in_use_reason(Ticket.objects.get(pk=ticket.pk))}
        assert in_use == {live_session.pk, pending_task.pk, leased.pk}
