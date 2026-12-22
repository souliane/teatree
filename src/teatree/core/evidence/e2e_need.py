"""Whether a change needs an e2e run: three verdicts, and the recorded assessment that settles the unsure one.

A path classifier can be certain a change shows nothing to a person (a spec, a migration, CI) or certain it does
(a template, a style sheet, a route). Application logic in a frontend ``.ts`` file is neither: a trim guard in a
form validator and a rewritten notification handler look the same to a glob. The overlay says so with
:attr:`E2eNeed.UNCERTAIN`, and the gates then read one recorded assessment instead of calling a model themselves,
because they run inside the completion lock.

The assessment is read, never made, here. It counts only when every one of these holds: it says NO, it says it is
confident, it names the head being gated and the tree the ticket's checkouts hold now, and it covers every file being
classified. A missing, stale, malformed, unsure or YES record is no assessment, so the change needs e2e.
"""

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket
    from teatree.core.models.types import E2eNeedAssessmentRecord

logger = logging.getLogger(__name__)

ASSESSMENT_KEY = "e2e_need_assessment"
REASON_CHARS = 300


class E2eNeed(StrEnum):
    NO = "no"
    YES = "yes"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True, slots=True)
class E2eAssessment:
    """One assessor answer: whether the change shows in the application, and whether the assessor is sure."""

    visible: bool
    confident: bool
    reason: str
    model: str = ""

    @property
    def settles_as_no(self) -> bool:
        return not self.visible and self.confident


def _heads(ticket: "Ticket") -> list[str]:
    from teatree.core.models.ticket_checkouts import checkout_heads

    return sorted(checkout_heads(ticket))


def record_of(assessment: E2eAssessment, *, heads: Iterable[str], files: Iterable[str]) -> "E2eNeedAssessmentRecord":
    """The durable form: the assessment bound to the checkout heads and the changed files it judged."""
    return {
        "heads": sorted(heads),
        "files": sorted(set(files)),
        "visible": assessment.visible,
        "confident": assessment.confident,
        "reason": assessment.reason[:REASON_CHARS],
        "model": assessment.model,
    }


def assessed_reason(ticket: "Ticket") -> str:
    record = (ticket.extra or {}).get(ASSESSMENT_KEY)
    reason = record.get("reason") if isinstance(record, Mapping) else ""
    return str(reason or "no reason was given")


def assessed_not_visible(ticket: "Ticket", changed_files: Iterable[str], *, head_sha: str) -> bool:
    """True only when a confident NO is recorded for *head_sha*, the checkouts' current tree and these files."""
    record = (ticket.extra or {}).get(ASSESSMENT_KEY)
    if not isinstance(record, Mapping):
        return False
    if record.get("visible") is not False or record.get("confident") is not True:
        return False
    recorded_heads, recorded_files = record.get("heads"), record.get("files")
    if not isinstance(recorded_heads, list) or not isinstance(recorded_files, list):
        return False
    recorded = sorted(str(head) for head in recorded_heads)
    heads = _heads(ticket)
    if not heads or heads != recorded or head_sha not in recorded:
        return False
    return set(changed_files) <= {str(path) for path in recorded_files}


def assessed_at_heads(ticket: "Ticket") -> bool:
    """Whether an assessment, whatever it found, is recorded for the checkouts' current heads."""
    record = (ticket.extra or {}).get(ASSESSMENT_KEY)
    heads = record.get("heads") if isinstance(record, Mapping) else None
    return isinstance(heads, list) and sorted(str(head) for head in heads) == _heads(ticket) != []
