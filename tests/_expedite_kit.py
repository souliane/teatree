"""A test ticket is due the way the forge makes it, or expedited the way an admin's ``ticket expedite`` records it."""

from collections.abc import Iterable, Sequence
from unittest import TestCase
from unittest.mock import patch

from django.utils import timezone

from teatree.core.modelkit.due_date import DUE_DATE
from teatree.core.models import OperatorIdentity
from teatree.core.models.ticket import Ticket
from teatree.core.models.transition import TicketPriorityChange
from teatree.types import RawAPIDict
from tests._registered_person import registered


def due_today(*, expedited: bool = True) -> dict[str, str]:
    return {DUE_DATE: timezone.localdate().isoformat()} if expedited else {}


def expedite_rows(tickets: Iterable[Ticket]) -> None:
    for ticket in tickets:
        ticket.merge_extra(set_keys=due_today())


def admin_expedite(ticket: Ticket, *, by: str = "gitlab:owner") -> None:
    if not OperatorIdentity.objects.may_authorize(by):
        registered(by)
    ticket.merge_extra(set_keys=due_today())
    TicketPriorityChange.objects.create(ticket=ticket, expedited=True, source="cli", requested_by=by)


class DueLabelForge:
    """An in-memory forge holding each issue's labels and own due date; a URL in ``unavailable`` refuses its write."""

    def __init__(self) -> None:
        self.issues: dict[str, RawAPIDict] = {}
        self.writes: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = []
        self.unavailable: set[str] = set()

    def _issue(self, url: str) -> RawAPIDict:
        return self.issues.setdefault(url, {"web_url": url, "labels": []})

    def repo_for_issue_url(self, url: str) -> str:
        return url

    def get_issue(self, url: str) -> RawAPIDict:
        return dict(self._issue(url))

    def edit_issue_labels(self, *, issue_url: str, add: Sequence[str] = (), remove: Sequence[str] = ()) -> RawAPIDict:
        if issue_url in self.unavailable:
            return {"error": "the forge is unavailable"}
        issue = self._issue(issue_url)
        kept = [label for label in issue["labels"] if label not in remove]
        issue["labels"] = kept + [label for label in add if label not in kept]
        self.writes.append((issue_url, tuple(add), tuple(remove)))
        return dict(issue)


def use_due_label_forge(case: TestCase) -> DueLabelForge:
    """Route every expedite of *case* to one in-memory forge; the leak gate has its own tests."""
    forge = DueLabelForge()
    for patcher in (
        patch("teatree.core.issue_writes.due_date_write.code_host_for_writing", return_value=forge),
        patch("teatree.core.issue_hygiene.route_forge_write", side_effect=lambda **kw: kw["text"]),
    ):
        patcher.start()
        case.addCleanup(patcher.stop)
    return forge
