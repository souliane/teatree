"""``core.issue_title`` reads/fetches a forge title; the signal seeds new cards."""

from unittest.mock import MagicMock, patch

import pytest
from django.db import transaction
from django.test import TestCase, TransactionTestCase

from teatree.core import issue_title as it
from teatree.core.backend_protocols import PrMessage
from teatree.core.issue_title import fetch_issue_title, read_issue_title
from teatree.core.models import PullRequest, Ticket


class TestReadIssueTitle:
    def test_reads_title_string(self) -> None:
        assert read_issue_title({"title": "Fix the widget"}) == "Fix the widget"

    def test_missing_title_is_blank(self) -> None:
        assert read_issue_title({"number": 5}) == ""

    def test_non_string_title_is_blank(self) -> None:
        assert read_issue_title({"title": 123}) == ""


class TestFetchIssueTitle(TestCase):
    def test_sentinel_url_never_touches_the_forge(self) -> None:
        ticket = Ticket.objects.create(issue_url="scanning-news://t3-teatree")
        with patch.object(it, "get_backend_provider") as provider:
            assert fetch_issue_title(ticket) == ""
        provider.assert_not_called()

    def test_forge_url_reads_title_via_provider(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://github.com/o/r/issues/9")
        host = MagicMock()
        host.get_issue.return_value = {"title": "A real title"}
        provider = MagicMock()
        provider.get_code_host_for_url.return_value = host
        with (
            patch.object(it, "get_overlay_for_ticket", return_value=MagicMock()),
            patch.object(it, "get_backend_provider", return_value=provider),
        ):
            assert fetch_issue_title(ticket) == "A real title"
        host.fetch_pr_message.assert_not_called()

    def test_merge_request_url_reads_the_merge_request_title(self) -> None:
        for url, slug, pr_id in (
            ("https://gitlab.example/g/r/-/merge_requests/7", "g/r", 7),
            ("https://github.com/o/r/pull/12", "o/r", 12),
        ):
            with self.subTest(url=url):
                ticket = Ticket.objects.create(issue_url=url)
                host = MagicMock()
                host.get_issue.return_value = {"error": "Not an issue URL"}
                host.fetch_pr_message.return_value = PrMessage(title="Fix the widget", body="the body")
                provider = MagicMock()
                provider.get_code_host_for_url.return_value = host
                with (
                    patch.object(it, "get_overlay_for_ticket", return_value=MagicMock()),
                    patch.object(it, "get_backend_provider", return_value=provider),
                ):
                    assert fetch_issue_title(ticket) == "Fix the widget"
                host.fetch_pr_message.assert_called_once_with(slug=slug, pr_id=pr_id)

    def test_unreadable_merge_request_raises(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://gitlab.example/g/r/-/merge_requests/7")
        host = MagicMock()
        host.fetch_pr_message.return_value = None
        provider = MagicMock()
        provider.get_code_host_for_url.return_value = host
        with (
            patch.object(it, "get_overlay_for_ticket", return_value=MagicMock()),
            patch.object(it, "get_backend_provider", return_value=provider),
            pytest.raises(it.MergeRequestTitleUnreadableError),
        ):
            fetch_issue_title(ticket)

    def test_merge_request_forge_error_reaches_the_caller(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://gitlab.example/g/r/-/merge_requests/7")
        host = MagicMock()
        host.fetch_pr_message.side_effect = RuntimeError("forge unavailable")
        provider = MagicMock()
        provider.get_code_host_for_url.return_value = host
        with (
            patch.object(it, "get_overlay_for_ticket", return_value=MagicMock()),
            patch.object(it, "get_backend_provider", return_value=provider),
            pytest.raises(RuntimeError, match="forge unavailable"),
        ):
            fetch_issue_title(ticket)

    def test_unresolved_host_is_blank(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://github.com/o/r/issues/9")
        provider = MagicMock()
        provider.get_code_host_for_url.return_value = None
        with (
            patch.object(it, "get_overlay_for_ticket", return_value=MagicMock()),
            patch.object(it, "get_backend_provider", return_value=provider),
        ):
            assert fetch_issue_title(ticket) == ""


class TestNewTicketTitleSignal(TransactionTestCase):
    """A newly-created forge ticket populates its card description after commit."""

    def test_description_populates_on_create(self) -> None:
        # In TransactionTestCase (autocommit) the create commits immediately, so
        # the post_save on_commit forge fetch runs synchronously inside create().
        host = MagicMock()
        host.get_issue.return_value = {"title": "Make the dashboard usable"}
        provider = MagicMock()
        provider.get_code_host_for_url.return_value = host
        with (
            patch.object(it, "get_overlay_for_ticket", return_value=MagicMock()),
            patch.object(it, "get_backend_provider", return_value=provider),
        ):
            ticket = Ticket.objects.create(issue_url="https://github.com/o/r/issues/42")
        ticket.refresh_from_db()
        assert ticket.extra["issue_title"] == "Make the dashboard usable"
        assert ticket.short_description == "Make the dashboard usable"

    def test_merge_request_ticket_gets_title_on_create(self) -> None:
        host = MagicMock()
        host.get_issue.return_value = {"error": "Not an issue URL"}
        host.fetch_pr_message.return_value = PrMessage(title="Fix the widget", body="")
        provider = MagicMock()
        provider.get_code_host_for_url.return_value = host
        with (
            patch.object(it, "get_overlay_for_ticket", return_value=MagicMock()),
            patch.object(it, "get_backend_provider", return_value=provider),
        ):
            ticket = Ticket.objects.create(issue_url="https://gitlab.example/g/r/-/merge_requests/7")
        ticket.refresh_from_db()
        assert ticket.extra["issue_title"] == "Fix the widget"
        assert ticket.short_description == "Fix the widget"

    def test_sentinel_ticket_stays_blank(self) -> None:
        with patch.object(it, "get_backend_provider") as provider:
            ticket = Ticket.objects.create(issue_url="scanning-news://t3-teatree")
        ticket.refresh_from_db()
        assert ticket.short_description == ""
        provider.assert_not_called()

    def test_linking_a_request_seeds_the_branch_ticket_after_commit(self) -> None:
        ticket = Ticket.objects.create(issue_url="auto:receipt")
        provider = MagicMock()
        host = provider.get_code_host_for_url.return_value
        host.fetch_pr_message.return_value = PrMessage("Repair receipts", "Record the receipt! A second sentence.")
        with (
            patch.object(it, "get_overlay_for_ticket"),
            patch.object(it, "get_backend_provider", return_value=provider),
        ):
            with transaction.atomic():
                PullRequest.objects.create(
                    ticket=ticket, repo="group/repo", iid="7", url="https://github.com/group/repo/pull/7"
                )
                host.fetch_pr_message.assert_not_called()

        ticket.refresh_from_db()
        assert ticket.extra["issue_title"] == "Repair receipts"
        assert ticket.short_description == "Record the receipt!"
        host.fetch_pr_message.assert_called_once_with(slug="group/repo", pr_id=7)

    def test_linking_a_branch_ticket_to_an_issue_uses_its_opening_sentence(self) -> None:
        for key in ("description", "body"):
            with self.subTest(key=key):
                ticket = Ticket.objects.create(issue_url=f"auto:receipt-{key}")
                provider = MagicMock()
                provider.get_code_host_for_url.return_value.get_issue.return_value = {
                    "title": "Repair receipts",
                    key: "## Context\n\nA receipt can span\ntwo lines. Details follow.",
                }
                with (
                    patch.object(it, "get_overlay_for_ticket"),
                    patch.object(it, "get_backend_provider", return_value=provider),
                ):
                    ticket.issue_url = f"https://github.com/group/{key}/issues/4"
                    ticket.save(update_fields=["issue_url"])
                ticket.refresh_from_db()
                assert ticket.extra["issue_title"] == "Repair receipts"
                assert ticket.short_description == "A receipt can span two lines."
