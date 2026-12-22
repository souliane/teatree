"""``ticket_backfill_titles`` stamps forge titles onto existing tickets."""

from unittest.mock import MagicMock, patch

import httpx
from django.core.management import call_command
from django.test import TestCase
from django_typer.management import TyperCommand

from teatree.core import issue_title as it
from teatree.core.backend_protocols import PrMessage
from teatree.core.management.commands.ticket_backfill_titles import Command
from teatree.core.models import PullRequest, Ticket


def _host_returning(title: str) -> MagicMock:
    host = MagicMock()
    host.get_issue.return_value = {"title": title}
    return host


def _merge_request_host(message: PrMessage | None) -> MagicMock:
    host = MagicMock()
    host.get_issue.return_value = {"error": "Not an issue URL"}
    host.fetch_pr_message.return_value = message
    return host


class TicketBackfillTitlesTests(TestCase):
    def test_command_is_registered(self) -> None:
        assert issubclass(Command, TyperCommand)

    def _run(self, host: MagicMock) -> None:
        provider = MagicMock()
        provider.get_code_host_for_url.return_value = host
        with (
            patch.object(it, "get_overlay_for_ticket", return_value=MagicMock()),
            patch.object(it, "get_backend_provider", return_value=provider),
        ):
            call_command("ticket_backfill_titles")

    def test_fills_issue_title_and_short_description(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://github.com/o/r/issues/9")
        self._run(_host_returning("Real forge title"))
        ticket.refresh_from_db()
        assert ticket.extra["issue_title"] == "Real forge title"
        assert ticket.short_description == "Real forge title"

    def test_skips_synthetic_loop_keys(self) -> None:
        ticket = Ticket.objects.create(issue_url="scanning-news://t3-teatree")
        host = _host_returning("should never be fetched")
        self._run(host)
        ticket.refresh_from_db()
        host.get_issue.assert_not_called()
        assert ticket.short_description == ""

    def test_is_idempotent(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://github.com/o/r/issues/9")
        self._run(_host_returning("First title"))
        # A second run with a different title must not clobber the first.
        self._run(_host_returning("Different title"))
        ticket.refresh_from_db()
        assert ticket.extra["issue_title"] == "First title"
        assert ticket.short_description == "First title"

    def test_already_titled_ticket_is_not_refetched(self) -> None:
        Ticket.objects.create(
            issue_url="https://github.com/o/r/issues/9",
            extra={"issue_title": "already here"},
        )
        host = _host_returning("new")
        self._run(host)
        host.get_issue.assert_not_called()

    def test_fills_a_merge_request_ticket(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://gitlab.example/g/r/-/merge_requests/7")
        self._run(_merge_request_host(PrMessage(title="Fix the widget", body="")))
        ticket.refresh_from_db()
        assert ticket.extra["issue_title"] == "Fix the widget"
        assert ticket.short_description == "Fix the widget"

    def test_an_unreadable_merge_request_does_not_abort_the_sweep(self) -> None:
        unreadable = Ticket.objects.create(issue_url="https://gitlab.example/g/r/-/merge_requests/7")
        readable = Ticket.objects.create(issue_url="https://github.com/o/r/issues/9")
        host = _host_returning("Issue title")
        host.fetch_pr_message.return_value = None
        self._run(host)
        unreadable.refresh_from_db()
        readable.refresh_from_db()
        assert not unreadable.extra.get("issue_title")
        assert readable.extra["issue_title"] == "Issue title"

    def test_existing_branch_ticket_uses_its_linked_request_for_the_title_and_first_sentence(self) -> None:
        ticket = Ticket.objects.create(issue_url="auto:receipt")
        PullRequest.objects.create(
            ticket=ticket, repo="group/repo", iid="4", url="https://github.com/group/repo/pull/4"
        )
        host = _merge_request_host(PrMessage("Repair receipts", "## Summary\n\nSave every receipt. Retry later."))

        self._run(host)
        self._run(host)

        ticket.refresh_from_db()
        assert ticket.extra["issue_title"] == "Repair receipts"
        assert ticket.short_description == "Save every receipt."
        host.fetch_pr_message.assert_called_once_with(slug="group/repo", pr_id=4)

    def test_an_owner_edit_during_the_forge_read_survives_backfill(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://github.com/group/repo/issues/5")
        host = MagicMock()

        def during_read(url: str) -> dict[str, str]:
            Ticket.objects.filter(pk=ticket.pk).update(short_description="Owner wording")
            return {"title": "Issue title", "body": "Describe the fault. More detail."}

        host.get_issue.side_effect = during_read
        self._run(host)

        ticket.refresh_from_db()
        assert ticket.short_description == "Owner wording"
        assert ticket.extra["issue_title"] == "Issue title"

    def test_an_unavailable_request_leaves_its_ticket_retryable_and_the_sweep_continues(self) -> None:
        branch = Ticket.objects.create(issue_url="auto:unavailable")
        PullRequest.objects.create(
            ticket=branch, repo="group/repo", iid="4", url="https://github.com/group/repo/pull/4"
        )
        issue = Ticket.objects.create(issue_url="https://github.com/group/repo/issues/5")
        host = _host_returning("Issue title")
        host.fetch_pr_message.side_effect = [httpx.ReadTimeout("unavailable"), PrMessage("Recovered", "Read it again.")]

        self._run(host)
        issue.refresh_from_db()
        branch.refresh_from_db()
        assert issue.short_description == "Issue title"
        assert not branch.short_description
        self._run(host)
        branch.refresh_from_db()
        assert branch.short_description == "Read it again."
