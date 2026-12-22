"""A delivered ticket closes the issue its merge left open, once, and only an issue the factory may close."""

import os
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase

from teatree.core.backend_protocols import IssueCloseReason
from teatree.core.merge import delivered_issue_close
from teatree.core.merge.delivered_issue_close import CLOSED_KEY, RATIONALE, STEALTH_RATIONALE, close_delivered_issue
from teatree.core.models import Ticket
from teatree.deployment_mode import MODE_SETTING
from tests._project_audience_kit import OWNER, project_seen_by
from tests.teatree_core.test_issue_hygiene import _ISSUE, _ClosingHost, _issue, _no_scrub


def _ticket(state: str = Ticket.State.DELIVERED, *, url: str = _ISSUE, role: str = Ticket.Role.AUTHOR) -> Ticket:
    return Ticket.objects.create(overlay="acme", issue_url=url, state=state, role=role)


class TestADeliveredTicketClosesItsIssue(TestCase):
    def _close(self, ticket: Ticket, host: _ClosingHost | None) -> str:
        provider = SimpleNamespace(get_code_host_for_url=lambda _overlay, _url: host)
        with (
            _no_scrub(),
            patch.object(delivered_issue_close, "get_backend_provider", return_value=provider),
            patch.object(delivered_issue_close, "get_overlay", return_value=object()),
        ):
            return close_delivered_issue(ticket)

    def test_an_issue_still_open_after_the_merge_is_closed_as_completed_once(self) -> None:
        host = _ClosingHost({_ISSUE: _issue(_ISSUE)})
        ticket = _ticket()

        first, second = self._close(ticket, host), self._close(ticket, host)

        ticket.refresh_from_db()
        assert (first, second) == ("closed", "")
        assert host.closes == [(_ISSUE, IssueCloseReason.COMPLETED)]
        assert ticket.extra[CLOSED_KEY] == "closed"

    def test_in_stealth_the_closing_rationale_does_not_name_the_factory(self) -> None:
        host = _ClosingHost({_ISSUE: _issue(_ISSUE)})

        with patch.dict(os.environ, {MODE_SETTING: "personal"}):
            self._close(_ticket(), host)

        description = "\n".join(body for _, body in host.updates)
        assert (STEALTH_RATIONALE in description, RATIONALE in description) == (True, False)

    def test_in_stealth_an_issue_its_person_alone_sees_keeps_the_full_rationale(self) -> None:
        host = _ClosingHost({_ISSUE: _issue(_ISSUE)})

        with (
            patch.dict(os.environ, {MODE_SETTING: "personal"}),
            project_seen_by(OWNER, project="acme/widgets", site="https://gitlab.com"),
        ):
            self._close(_ticket(), host)

        assert RATIONALE in "\n".join(body for _, body in host.updates)

    def test_an_issue_its_closing_keyword_already_closed_is_left_alone_and_not_read_twice(self) -> None:
        host = _ClosingHost({_ISSUE: _issue(_ISSUE, state="closed")})
        ticket = _ticket()

        assert self._close(ticket, host) == "already_closed"
        assert (host.closes, host.updates) == ([], [])

    def test_an_issue_somebody_else_filed_is_not_closed_by_the_factory(self) -> None:
        host = _ClosingHost({_ISSUE: _issue(_ISSUE, author="a.colleague")})

        assert self._close(_ticket(), host) == "external_refused"
        assert host.closes == []

    def test_a_ticket_that_is_only_merged_closes_nothing(self) -> None:
        host = _ClosingHost({_ISSUE: _issue(_ISSUE)})

        assert self._close(_ticket(Ticket.State.MERGED), host) == ""
        assert host.closes == []

    def test_a_merge_request_a_loop_row_or_a_reviewer_ticket_is_never_closed(self) -> None:
        host = _ClosingHost({})
        merge_request = _ticket(url="https://gitlab.com/acme/widgets/-/merge_requests/4")
        reviewer = _ticket(url="https://gitlab.com/acme/widgets/-/issues/8", role=Ticket.Role.REVIEWER)

        assert [self._close(ticket, host) for ticket in (merge_request, reviewer)] == ["", ""]
        assert host.closes == []

    def test_a_forge_that_does_not_answer_decides_nothing_so_a_later_delivery_pass_may_try_again(self) -> None:
        ticket = _ticket()

        assert [self._close(ticket, None), self._close(ticket, _ClosingHost({}))] == ["", ""]
        ticket.refresh_from_db()
        assert CLOSED_KEY not in (ticket.extra or {})
