"""What a review called blocking without a reproduction: the coder checks each point, the next review reads the outcome.

Such a finding never makes a verdict hold, so it is no fix to order. It is no note to drop either: it goes to the coding
round as a numbered question, the round's result answers every number, and the answers stand in the next review's brief.
"""

import re
from collections.abc import Iterable, Mapping
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from teatree.core.modelkit.phases import phase_spellings

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket

CHECKED_FINDINGS_KEY: Final = "checked_findings"


class CheckOutcome(StrEnum):
    FIXED = "fixed"
    NOT_TRUE = "not_true"


CHECK_FIRST_HEADING: Final = (
    "Check first: is each of these true or not? The review called it blocking but gave no reproduction. Fix it if it "
    "is true, and change nothing for it if it is not. Answer every one in the result: "
    f'"{CHECKED_FINDINGS_KEY}": [{{"id": "C1", "outcome": "{CheckOutcome.FIXED}"|"{CheckOutcome.NOT_TRUE}", '
    '"evidence": "<the test, diff or output that shows it>"}]. If none is true and nothing else is left to fix, make '
    "no commit and return already_fixed beside the answers."
)

CHECKED_FINDINGS_SCHEMA_PROPERTY = {
    "type": "array",
    "description": "One answer per point the brief lists under Check first.",
    "items": {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "outcome": {"type": "string", "enum": [outcome.value for outcome in CheckOutcome]},
            "evidence": {"type": "string"},
        },
        "required": ["id", "outcome", "evidence"],
        "additionalProperties": False,
    },
}

_ASKED = re.compile(r"^- (?P<id>C\d+) (?P<point>.+)$", re.MULTILINE)


def numbered(blocks: Iterable[str]) -> list[str]:
    """Each rendered finding with the number its answer names."""
    return [f"- C{index} {block.removeprefix('- ')}" for index, block in enumerate(blocks, start=1)]


def asked_checks(reason: str) -> dict[str, str]:
    """The points a coding round's *reason* asks it to check, by number."""
    _, heading, listed = reason.partition("\nCheck first: ")
    return {match["id"]: match["point"] for match in _ASKED.finditer(listed)} if heading else {}


def _answers(result: Mapping[str, object]) -> dict[str, str]:
    """The answers *result* gives, by number; one without a known outcome or evidence is no answer."""
    rows = result.get(CHECKED_FINDINGS_KEY)
    given = [row for row in rows if isinstance(row, Mapping)] if isinstance(rows, list) else []
    return {
        str(row.get("id")): f"{row['outcome']} ({evidence})"
        for row in given
        if row.get("outcome") in set(CheckOutcome) and (evidence := str(row.get("evidence") or "").strip())
    }


def unanswered_checks_error(reason: str, result: Mapping[str, object]) -> str:
    """Why *result* does not finish the round *reason* started: the points it was asked to check and left open."""
    if result.get("needs_user_input"):
        return ""
    given = _answers(result)
    if not (unanswered := [number for number in asked_checks(reason) if number not in given]):
        return ""
    return (
        f"missing required evidence for phase 'coding': {CHECKED_FINDINGS_KEY} answers {', '.join(unanswered)} not at "
        f"all, or without an outcome ({' or '.join(CheckOutcome)}) and evidence"
    )


def checked_findings_brief_lines(ticket: "Ticket") -> tuple[str, ...]:
    """What the newest finished coding round of *ticket* answered to the points it was asked to check first."""
    rounds = ticket.tasks.filter(phase__in=phase_spellings("coding"), status=ticket.tasks.model.Status.COMPLETED)
    newest = rounds.order_by("-pk").first()
    if newest is None or not (asked := asked_checks(newest.execution_reason)):
        return ()
    results = newest.attempts.filter(result__has_key=CHECKED_FINDINGS_KEY).order_by("-pk")
    given = _answers(results.values_list("result", flat=True).first() or {})
    return (
        "",
        (
            "CHECKED SINCE THE LAST REVIEW: it called these blocking without a reproduction, and the coder answered. "
            "The answers are the author's, so verify them. Return one as blocking again only with a reproduction."
        ),
        *(f"- {point}: {given.get(number, 'no answer was recorded')}" for number, point in asked.items()),
    )
