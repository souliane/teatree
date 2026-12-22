"""The one writer of an issue description stores its digest first and gives it back when the forge refuses."""

import pytest
from django.test import TestCase

from teatree.core.issue_description import RECENT_WRITES_KEPT, description_digest, write_issue_description
from teatree.core.models import Ticket

ISSUES_URL = "https://gitlab.com/team/project/-/issues/7"
WORK_ITEMS_URL = "https://gitlab.com/team/project/-/work_items/7"


class RecordingHost:
    def __init__(self, ticket: Ticket) -> None:
        self.ticket = ticket
        self.stamped_at_write: object = None

    def update_issue(self, *, issue_url: str, body: str) -> dict[str, str]:
        self.ticket.refresh_from_db()
        self.stamped_at_write = self.ticket.extra.get("issue_description_sha")
        return {"url": issue_url, "body": body}


class TestWritingADescription(TestCase):
    def test_the_digest_is_stored_before_the_write_on_the_ticket_whichever_url_form_it_carries(self) -> None:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, issue_url=WORK_ITEMS_URL)
        host = RecordingHost(ticket)

        result = write_issue_description(host, issue_url=ISSUES_URL, body="New text\r\nSecond line  ")

        assert result["body"] == "New text\r\nSecond line  "
        assert host.stamped_at_write == description_digest("New text\nSecond line")

    def test_the_recent_writes_are_kept_newest_last_and_only_so_many(self) -> None:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, issue_url=ISSUES_URL)
        host = RecordingHost(ticket)
        bodies = [f"Text {number}" for number in range(RECENT_WRITES_KEPT + 2)]

        for body in (*bodies, bodies[-1]):
            write_issue_description(host, issue_url=ISSUES_URL, body=body)

        ticket.refresh_from_db()
        assert (
            ticket.extra["issue_description_written_shas"]
            == [description_digest(b) for b in bodies][-RECENT_WRITES_KEPT:]
        )

    def test_a_ticket_of_another_issue_keeps_what_it_had(self) -> None:
        other = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, issue_url=ISSUES_URL.replace("7", "8"))

        write_issue_description(RecordingHost(other), issue_url=ISSUES_URL, body="x")

        other.refresh_from_db()
        assert "issue_description_sha" not in other.extra


class RefusingHost:
    def __init__(self, answer: dict[str, str] | None = None) -> None:
        self.answer = answer

    def update_issue(self, *, issue_url: str, body: str) -> dict[str, str]:
        if self.answer is None:
            message = "forge down"
            raise ConnectionError(message)
        return self.answer


class TestARefusedWrite(TestCase):
    def test_a_write_that_raises_gives_the_digest_back_and_keeps_what_was_stored_before(self) -> None:
        earlier = description_digest("Earlier")
        ticket = Ticket.objects.create(
            overlay="test",
            role=Ticket.Role.AUTHOR,
            issue_url=ISSUES_URL,
            extra={"issue_description_sha": earlier, "issue_description_written_shas": [earlier]},
        )

        with pytest.raises(ConnectionError):
            write_issue_description(RefusingHost(), issue_url=ISSUES_URL, body="New text")

        ticket.refresh_from_db()
        assert ticket.extra["issue_description_sha"] == earlier
        assert ticket.extra["issue_description_written_shas"] == [earlier]

    def test_an_error_answer_gives_the_digest_back_on_a_ticket_that_stored_nothing_before(self) -> None:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.AUTHOR, issue_url=ISSUES_URL)

        result = write_issue_description(RefusingHost({"error": "not found"}), issue_url=ISSUES_URL, body="New text")

        ticket.refresh_from_db()
        assert result == {"error": "not found"}
        assert "issue_description_sha" not in ticket.extra
        assert ticket.extra["issue_description_written_shas"] == []
