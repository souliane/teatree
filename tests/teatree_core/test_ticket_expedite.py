"""Expediting a ticket: its due date, the forge write behind the CLI, the statusline chip."""

import datetime as dt
from typing import cast

import pytest
from django.apps import apps
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.core.gates.merge_evidence_gate import NoMergeEvidenceError
from teatree.core.management.commands._ticket_show import TicketShowResult, render_ticket_show
from teatree.core.modelkit.due_date import DUE_DATE
from teatree.core.models import MergeAudit, MergeClear, Ticket
from teatree.core.models.transition import TicketPriorityChange
from teatree.loop.rendering_classification import ActiveTicketRow
from teatree.loop.rendering_items import _LinkCtx
from teatree.loop.rendering_zones import _link, _render_ticket_line
from tests._expedite_kit import due_today, use_due_label_forge
from tests._registered_person import registered


class TestExpediteModel(TestCase):
    def test_defaults_false(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        assert ticket.due_now is False
        assert ticket.admin_expedited() is False

    def test_admin_expedited_once_an_admin_ran_the_expedite(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", extra=due_today())
        TicketPriorityChange.objects.create(ticket=ticket, expedited=True, source="cli", requested_by="gitlab:alice")
        assert ticket.admin_expedited() is False

        registered("gitlab:alice")

        assert ticket.admin_expedited() is True

    def test_a_ticket_is_due_now_once_its_due_date_has_come(self) -> None:
        today = timezone.localdate()
        overdue = Ticket.objects.create(extra={DUE_DATE: (today - dt.timedelta(days=3)).isoformat()})
        later = Ticket.objects.create(extra={DUE_DATE: (today + dt.timedelta(days=1)).isoformat()})

        assert (overdue.due_now, later.due_now) == (True, False)


def _merged_on_the_forge(ticket: Ticket) -> None:
    clear = MergeClear.objects.create(
        ticket=ticket,
        pr_id=42,
        slug="souliane/teatree",
        reviewed_sha="a" * 40,
        reviewer_identity="cold-reviewer",
        gh_verify_result=MergeClear.VerifyResult.GREEN,
        blast_class=MergeClear.BlastClass.LOGIC,
    )
    MergeAudit.objects.create(clear=clear, merged_sha="a" * 40, required_checks_status="green")


class TestExpediteEndsAtMerge(TestCase):
    def test_a_ticket_merged_from_review_is_no_longer_expedited(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", extra=due_today(), state=Ticket.State.REVIEW_REQUESTED)
        _merged_on_the_forge(ticket)
        with self.captureOnCommitCallbacks(execute=False):
            ticket.mark_merged()
            ticket.save()

        ticket.refresh_from_db()
        assert (ticket.state, ticket.due_now) == (Ticket.State.MERGED, False)

    def test_a_ticket_reconciled_to_merged_is_no_longer_expedited(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", extra=due_today(), state=Ticket.State.WORK_STARTED)
        _merged_on_the_forge(ticket)
        with self.captureOnCommitCallbacks(execute=False):
            ticket.reconcile_merged()
            ticket.save()

        ticket.refresh_from_db()
        assert (ticket.state, ticket.due_now) == (Ticket.State.MERGED, False)

    def test_a_refused_merge_keeps_the_expedite(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", extra=due_today(), state=Ticket.State.REVIEW_REQUESTED)
        with pytest.raises(NoMergeEvidenceError):
            ticket.mark_merged()

        assert Ticket.objects.get(pk=ticket.pk).due_now

    def test_an_ignored_ticket_is_no_longer_expedited(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", extra=due_today())
        ticket.ignore()
        assert Ticket.objects.get(pk=ticket.pk).due_now
        ticket.save()

        assert not Ticket.objects.get(pk=ticket.pk).due_now


_ISSUE = "https://gitlab.com/acme/widgets/-/issues/7"


class TestExpediteCommand(TestCase):
    def setUp(self) -> None:
        self.forge = use_due_label_forge(self)
        self.today = timezone.localdate().isoformat()

    def _ticket(self, **fields: object) -> Ticket:
        return Ticket.objects.create(overlay="t3-teatree", issue_url=_ISSUE, **fields)

    def _changes(self, ticket: Ticket) -> list[tuple[bool, str]]:
        changes = apps.get_model("core", "TicketPriorityChange").objects.filter(ticket=ticket).order_by("pk")
        return list(changes.values_list("expedited", "source"))

    def test_expedite_writes_today_as_the_issues_due_date(self) -> None:
        ticket = self._ticket()
        result = cast("dict[str, object]", call_command("ticket", "expedite", str(ticket.pk)))

        assert result["expedited"] is True
        assert self.forge.writes == [(_ISSUE, (f"due:{self.today}",), ())]
        ticket.refresh_from_db()
        assert (ticket.extra[DUE_DATE], ticket.due_now) == (self.today, True)

    def test_repeated_cli_requests_record_only_the_two_actual_priority_changes(self) -> None:
        ticket = self._ticket()
        for off in (False, False, True, True):
            call_command("ticket", "expedite", str(ticket.pk), off=off)

        ticket.refresh_from_db()
        assert not ticket.due_now
        assert self.forge.issues[_ISSUE]["labels"] == []
        assert self._changes(ticket) == [(True, "cli"), (False, "cli")]

    def test_unrelated_save_of_an_older_copy_keeps_a_newer_expedite(self) -> None:
        ticket = self._ticket()
        call_command("ticket", "expedite", str(ticket.pk))
        ticket.short_description = "Updated description"
        ticket.save()

        ticket.refresh_from_db()
        assert ticket.due_now
        assert ticket.short_description == "Updated description"

    def test_expedite_off_takes_every_due_label_up_to_today_off(self) -> None:
        later = (timezone.localdate() + dt.timedelta(days=9)).isoformat()
        self.forge.issues[_ISSUE] = {
            "web_url": _ISSUE,
            "labels": [f"due:{self.today}", "due:2020-01-02", f"due:{later}"],
        }
        ticket = self._ticket(extra=due_today())

        result = cast("dict[str, object]", call_command("ticket", "expedite", str(ticket.pk), off=True))

        assert result["expedited"] is False
        assert self.forge.issues[_ISSUE]["labels"] == [f"due:{later}"]
        ticket.refresh_from_db()
        assert (ticket.extra[DUE_DATE], ticket.due_now) == (later, False)

    def test_expedite_off_is_refused_while_the_issues_own_due_date_has_come(self) -> None:
        self.forge.issues[_ISSUE] = {"web_url": _ISSUE, "labels": [], DUE_DATE: "2020-01-02"}
        ticket = self._ticket(extra={DUE_DATE: "2020-01-02"})

        with pytest.raises(SystemExit):
            call_command("ticket", "expedite", str(ticket.pk), off=True)

        assert self.forge.writes == []
        assert Ticket.objects.get(pk=ticket.pk).due_now

    def test_a_ticket_with_no_forge_issue_is_refused(self) -> None:
        for issue_url in ("", "https://gitlab.com/acme/widgets/-/merge_requests/3"):
            ticket = Ticket.objects.create(overlay="t3-teatree", issue_url=issue_url)
            with pytest.raises(SystemExit):
                call_command("ticket", "expedite", str(ticket.pk))
            assert not Ticket.objects.get(pk=ticket.pk).due_now
        assert self.forge.writes == []

    def test_expedite_missing_ticket_exits(self) -> None:
        with pytest.raises(SystemExit):
            call_command("ticket", "expedite", "999999")

    def test_show_surfaces_the_expedite_chip(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", extra=due_today())
        result = cast("dict[str, object]", call_command("ticket", "show", str(ticket.pk)))
        assert result["expedited"] is True

    def test_show_omits_chip_for_normal_ticket(self) -> None:
        rendered = render_ticket_show(
            TicketShowResult(
                ticket_id=1,
                state="review_requested",
                overlay="t3-teatree",
                issue_url="",
                expedited=False,
                phases=[],
            ),
        )
        assert "expedite" not in rendered


class TestExpediteStatuslineChip:
    def test_chip_renders_for_expedited_ticket(self) -> None:
        line = _render_ticket_line(
            "t3-teatree",
            [ActiveTicketRow(number="42", state="coded", issue_url="", title="topic", expedite=True)],
            {},
            ctx=_LinkCtx(colorize=False, link=_link),
        )
        assert "⚡#42" in line

    def test_no_chip_for_normal_ticket(self) -> None:
        line = _render_ticket_line(
            "t3-teatree",
            [ActiveTicketRow(number="42", state="coded", issue_url="", title="topic", expedite=False)],
            {},
            ctx=_LinkCtx(colorize=False, link=_link),
        )
        assert "⚡" not in line
        assert "#42" in line
