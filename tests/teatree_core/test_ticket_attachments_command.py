"""``ticket attachments`` — inspect + fetch a ticket's attachments."""

import io
import tempfile
from pathlib import Path
from typing import cast
from unittest import mock

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.models import Ticket
from tests.teatree_backends.test_attachment_fetchers import IN_SCOPE_ISSUE, headless_notion, page_url

_GITLAB = "/uploads/" + "a" * 32 + "/spec.pdf"


class TestAttachmentsCommand(TestCase):
    def _ticket(self) -> Ticket:
        return Ticket.objects.create(overlay="t3-teatree", extra={"branch": "1-feat"})

    def test_lists_a_missing_attachment(self) -> None:
        ticket = self._ticket()
        att_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with (
            mock.patch(
                "teatree.core.management.commands._attachment_commands.ticket_text_sources",
                return_value=[f"spec {_GITLAB}"],
            ),
            mock.patch(
                "teatree.core.management.commands._attachment_commands.attachments_dir_for",
                return_value=att_dir,
            ),
        ):
            result = cast("dict[str, object]", call_command("ticket", "attachments", str(ticket.pk)))

        assert result["missing"] == 1
        entries = cast("list[dict[str, object]]", result["entries"])
        assert entries[0]["source_url"] == _GITLAB
        assert entries[0]["fetched"] is False

    def test_zero_attachment_ticket_reports_none(self) -> None:
        ticket = self._ticket()
        att_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with (
            mock.patch(
                "teatree.core.management.commands._attachment_commands.ticket_text_sources",
                return_value=["no attachments in this issue"],
            ),
            mock.patch(
                "teatree.core.management.commands._attachment_commands.attachments_dir_for",
                return_value=att_dir,
            ),
        ):
            result = cast("dict[str, object]", call_command("ticket", "attachments", str(ticket.pk)))

        assert result["missing"] == 0
        assert result["entries"] == []

    def test_fetch_writes_a_notion_page_as_markdown_on_a_box_with_no_browser(self) -> None:
        notion = headless_notion(self)
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url=IN_SCOPE_ISSUE, extra={"branch": "1-feat"})
        att_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))

        with (
            mock.patch(
                "teatree.core.management.commands._attachment_commands.ticket_text_sources",
                return_value=[f"mock {page_url(notion)}"],
            ),
            mock.patch(
                "teatree.core.management.commands._attachment_commands.attachments_dir_for",
                return_value=att_dir,
            ),
        ):
            result = cast("dict[str, object]", call_command("ticket", "attachments", str(ticket.pk), fetch=True))

        assert result["missing"] == 0
        entries = cast("list[dict[str, object]]", result["entries"])
        assert [entry["fetched"] for entry in entries] == [True]
        (cached,) = att_dir.iterdir()
        provenance, _, page = cached.read_text(encoding="utf-8").partition("\n\n")
        assert provenance.startswith(f"<!-- {page_url(notion)} read by ")
        assert page.startswith("# Spec")

    def test_a_missing_attachment_names_the_cli_group_not_the_stored_overlay(self) -> None:
        ticket = self._ticket()
        out = io.StringIO()
        with (
            mock.patch(
                "teatree.core.management.commands._attachment_commands.ticket_text_sources",
                return_value=[f"spec {_GITLAB}"],
            ),
            mock.patch(
                "teatree.core.management.commands._attachment_commands.attachments_dir_for",
                return_value=Path(self.enterContext(tempfile.TemporaryDirectory())),
            ),
        ):
            call_command("ticket", "attachments", str(ticket.pk), stdout=out)

        assert f"fetch with: t3 teatree ticket attachments {ticket.pk} --fetch" in out.getvalue()

    def test_missing_ticket_exits(self) -> None:
        with pytest.raises(SystemExit):
            call_command("ticket", "attachments", "999999")
