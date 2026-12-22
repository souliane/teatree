"""Seed a planless ticket's rubric from its issue's Acceptance section, reporting every way that fails."""

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING

from django.db import transaction

from teatree.core.gates.issue_coverage import holds_on_issue, read_ticket_issue, stated_texts, uncovered
from teatree.core.intake.acceptance_criteria import ACCEPTANCE_HEADING, acceptance_rows, classify_row, render_criterion
from teatree.core.intake.forge_payload import body_of
from teatree.core.models import Rubric
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.rubric import RubricCriterion, RubricError, criterion_text_hash
from teatree.core.models.rubric_restatement import dropped_rows
from teatree.utils.git_replay import asked

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend
    from teatree.core.models import Ticket

logger = logging.getLogger(__name__)

NOTICE_PREFIX = "Rubric not seeded:"
ISSUE_ROWS_KEY = "rubric_issue_rows"


def _texts(ticket: "Ticket") -> set[str]:
    rubric = Rubric.objects.active_for_ticket(ticket)
    return set(rubric.criteria.values_list("text", flat=True)) if rubric is not None else set()


def _derive(ticket: "Ticket", *, stated: Iterable[str], add: Iterable[str]) -> None:
    """Add the *add* items as rows and drop the rows an earlier read added that the issue no longer states.

    A failing row stays, as in a re-plan; a row a plan or an operator wrote was never recorded here, so it stays too.
    """
    current = {criterion_text_hash(render_criterion(item, classify_row(item))) for item in stated}
    with transaction.atomic():
        before = _texts(ticket)
        Rubric.add_criteria(ticket, [render_criterion(item, classify_row(item)) for item in add])
        created = {criterion_text_hash(text) for text in _texts(ticket) - before}
        extra = type(ticket).objects.select_for_update().get(pk=ticket.pk).extra or {}
        earlier = {str(row) for row in extra.get(ISSUE_ROWS_KEY) or []}
        rubric = Rubric.objects.active_for_ticket(ticket)
        rows = list(rubric.criteria) if rubric is not None else []
        doomed = [
            row for row in rows if row.text_hash in earlier - current and row.status != RubricCriterion.Status.FAIL
        ]
        graded = [row.pk for row in doomed if row.status != RubricCriterion.Status.PENDING]
        ledger = dropped_rows(RubricCriterion.objects.filter(pk__in=graded), kept=[])
        RubricCriterion.objects.filter(pk__in=[row.pk for row in doomed]).delete()
        kept = (earlier | created) - {row.text_hash for row in doomed}
        ticket.merge_extra(
            set_keys={ISSUE_ROWS_KEY: sorted(kept)},
            append_to_lists={"rubric_dropped": [*ledger]} if ledger else None,
        )


def _issue_body(host: "CodeHostBackend", issue_url: str) -> str | None:
    try:
        raw = host.get_issue(issue_url)
    except Exception:
        logger.exception("could not read %s to seed its rubric", issue_url)
        return None
    if raw.get("error"):
        logger.warning("could not read %s to seed its rubric: %s", issue_url, raw["error"])
        return None
    return body_of(raw)


def _seed(ticket: "Ticket", body: str) -> str:
    if not ACCEPTANCE_HEADING.search(body):
        return "the issue has no Acceptance section"
    rows = acceptance_rows(body)
    if not rows:
        return "the issue's Acceptance section lists no bullets"
    try:
        _derive(ticket, stated=rows, add=rows)
    except RubricError as exc:
        logger.warning("rubric seed for ticket %s refused: %s", ticket.pk, exc)
        return "its Acceptance rows were refused as unfalsifiable"
    return ""


def cover_issue_items(ticket: "Ticket") -> tuple[str, ...]:
    """Add each acceptance item of the open issue the rubric does not restate, in the issue's own words.

    A plan's criteria paraphrase the issue, and coverage is a textual match: without this the delivery reads as
    partial and its merge request loses the closing keyword. An unreadable issue adds nothing.
    """
    if not holds_on_issue(ticket):
        return ()
    items = asked(f"plan issue:{ticket.pk}:{ticket.issue_url}", lambda: _read_issue_items(ticket))
    try:
        missing = uncovered(items, stated_texts(ticket))
        if items:
            _derive(ticket, stated=items, add=missing)
    except RubricError as exc:
        logger.warning("ticket %s: the issue's acceptance items were refused as rubric rows: %s", ticket.pk, exc)
        return ()
    return missing


def _read_issue_items(ticket: "Ticket") -> tuple[str, ...]:
    try:
        return read_ticket_issue(ticket).items_for(ticket)
    except Exception:
        logger.warning("ticket %s: its issue could not be read to cover its acceptance items", ticket.pk, exc_info=True)
        return ()


def seed_rubric_notice(host: "CodeHostBackend", ticket: "Ticket | None", description: str) -> str:
    """*description*, with a notice appended when the rubric could not be seeded for a ticket with no plan."""
    if ticket is None or PlanArtifact.objects.filter(ticket=ticket).exists():
        return description
    body = _issue_body(host, ticket.issue_url)
    reason = "the issue could not be read" if body is None else _seed(ticket, body)
    return f"{description}\n\n{NOTICE_PREFIX} {reason}." if reason else description
