"""The merge disclosure gate: a PR that says it is unverified or incomplete does not merge.

This gate reads the title and body the bound merge publishes, at the same chokepoint, and refuses when any phrase in
``merge_disclosures.yaml`` matches. The phrase list is data in that one file; the guard-rail ratchet keeps it from
shrinking. A phrase counts only as the PR's own statement: text inside a code fence, an inline code span or a ``>``
quote is a mention, not a disclosure.

The rubric half of the same promise (every row of the PR's own ticket PASS at the live head) is
:func:`teatree.core.gates.rubric_gate.check_rubric_satisfied`, run at the same chokepoint for every merge path and
disabled by no setting, the standing self-signoff included. A refusal here names the ticket's rubric rows that are not
PASS, so the way forward is in the message.
"""

from dataclasses import dataclass
from itertools import starmap
from pathlib import Path

import yaml

from teatree.core.backend_protocols import PrMessage
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.models import PullRequest
from teatree.core.models.rubric import Rubric, RubricCriterion
from teatree.quality import disclosure_registry

_DISCLOSURES = Path(__file__).with_name("merge_disclosures.yaml")


@dataclass(frozen=True, slots=True)
class Disclosure:
    id: str
    excerpt: str


def disclosures_in(text: str) -> list[Disclosure]:
    """Every disclosure *text* makes about itself, with the words that matched (quoted and code text is skipped)."""
    rows = disclosure_registry.parse_rows(yaml.safe_load(_DISCLOSURES.read_text(encoding="utf-8")))
    return list(starmap(Disclosure, disclosure_registry.disclosures_in(rows, text)))


def assert_no_disclosure(target: str, message: PrMessage, *, slug: str = "", pr_id: int = 0) -> None:
    """Raise :class:`MergePreconditionError` when *message* discloses an unverified or incomplete state."""
    if not (found := disclosures_in(message.as_text())):
        return
    listing = "; ".join(f'"{item.excerpt}" ({item.id})' for item in found)
    msg = (
        f"{target}'s title/body discloses an unverified or incomplete state: {listing}. A merge on a disclosed gap is "
        f"how a PR with failing criteria landed.{_open_rows(slug, pr_id)} Compliant path: have an independent verifier "
        f"grade the rows (`t3 <overlay> ticket rubric-grade`), then edit the body to state the verified result; or "
        f"have the owner restate the rubric (`t3 <overlay> ticket rubric-set`). The CLEAR binds the head, not the body."
    )
    raise MergePreconditionError(msg)


def _open_rows(slug: str, pr_id: int) -> str:
    ticket = PullRequest.objects.owning_ticket(slug=slug, pr_id=pr_id) if slug else None
    rubric = Rubric.objects.active_for_ticket(ticket) if ticket else None
    if rubric is None:
        return ""
    rows = [f"[{row.status}] {row.text}" for row in rubric.criteria.exclude(status=RubricCriterion.Status.PASS)]
    return f" Rubric rows not PASS: {'; '.join(rows)}." if rows else ""
