"""A landing round's receipts: every open request it considered, in order, each with its one outcome.

They live on the carrier's ticket, so an edit of the carrier's forge text changes nothing; the carrier's body is
rendered from them.
"""

from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Self

from teatree.core.merge.head_overlap import CARRIES_MARKER
from teatree.core.models import PullRequest
from teatree.core.models.carrier_freeze import carried_by_url

if TYPE_CHECKING:
    from collections.abc import Callable

    from teatree.core.merge.landing_round import Assembly, RoundPlan
    from teatree.core.models import Ticket

RECEIPTS_KEY: Final = "landing_round"


class Outcome(StrEnum):
    CARRIED = "carried"
    LEFT_OUT = "left out"
    ISOLATED = "isolated"
    LANDED = "landed"
    MISSING = "missing from the target"
    RELEASED = "released"


@dataclass(slots=True)
class Receipt:
    url: str
    head: str
    outcome: str
    why: str = ""

    def settle(self, outcome: Outcome, why: str = "") -> None:
        self.outcome, self.why = outcome, why


@dataclass(slots=True)
class RoundReceipts:
    target: str
    receipts: list[Receipt] = field(default_factory=list)
    acted_at: str = ""
    held: str = ""
    held_since: str = ""

    @classmethod
    def declared(cls, target: str, plan: "RoundPlan", assembly: "Assembly", pr_url: "Callable[[int], str]") -> Self:
        carried = [Receipt(pr_url(head.pr_id), head.sha, Outcome.CARRIED) for head in assembly.merged]
        left_out = [
            Receipt(pr_url(head.pr_id), head.sha, Outcome.LEFT_OUT, why) for head, why in assembly.left_out(plan)
        ]
        return cls(target, carried + left_out)

    @classmethod
    def of(cls, ticket: "Ticket") -> Self | None:
        stored = (ticket.extra or {}).get(RECEIPTS_KEY)
        if not isinstance(stored, dict):
            return None
        return cls(
            str(stored.get("target", "")),
            [Receipt(**row) for row in stored.get("receipts", [])],
            **{key: str(stored.get(key, "")) for key in ("acted_at", "held", "held_since")},
        )

    def save(self, ticket: "Ticket") -> None:
        ticket.merge_extra(set_keys={RECEIPTS_KEY: asdict(self)})

    def acted(self, head: str) -> None:
        self.acted_at, self.held, self.held_since = head, "", ""

    def hold(self, head: str, cause: str, since: datetime) -> None:
        self.acted_at, self.held, self.held_since = head, cause, since.isoformat()

    def waits_at(self, head: str, retry_before: datetime) -> str:
        """Why the round leaves *head* alone: its rebuild after that head failed is not on the forge yet, or held."""
        if head != self.acted_at:
            return ""
        if not self.held:
            return f"the rebuild after the checks failed at {head} is not on the forge yet"
        if datetime.fromisoformat(self.held_since) > retry_before:
            return f"held since {self.held_since} at {head}: {self.held}"
        return ""

    @property
    def carried(self) -> list[Receipt]:
        return [receipt for receipt in self.receipts if receipt.outcome == Outcome.CARRIED]

    def text(self) -> str:
        """The carrier's body: the one round line, then every request in order with its outcome."""
        lines = [" ".join((CARRIES_MARKER, *(receipt.url for receipt in self.carried))), ""]
        for n, receipt in enumerate(self.receipts, start=1):
            why = f": {receipt.why}" if receipt.why else ""
            lines.append(f"{n}. {receipt.url} at {receipt.head or 'an unread head'}, {receipt.outcome}{why}")
        return "\n".join(lines) + "\n"


def carrier_may_close(member: "Ticket") -> bool:
    """Whether the carrier of *member* may stand as its merge: always for a hand-made round, else once it landed."""
    carrier = PullRequest.objects.recorded_row(carried_by_url(member))
    receipts = RoundReceipts.of(carrier.ticket) if carrier is not None else None
    if receipts is None:
        return True
    own = set(PullRequest.objects.filter(ticket=member).values_list("url", flat=True))
    return any(receipt.url in own and receipt.outcome == Outcome.LANDED for receipt in receipts.receipts)
