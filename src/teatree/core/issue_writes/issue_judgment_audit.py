"""Private records of issue duplicate judgments."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Self

from teatree.core.send_proxy import forge_from_url, record_private_audit

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from teatree.core.issue_hygiene import IssueDraft


@dataclass(frozen=True)
class CreateDecision:
    """One judgment about one open candidate.

    ``fits`` marks the candidate the request should be folded into; otherwise
    *reason* must say why it was rejected, and that reason is written into the
    private audit row so the judgment remains inspectable without publishing it.
    """

    candidate_url: str
    fits: bool = False
    reason: str = ""

    @classmethod
    def from_wire(cls, entry: "Mapping[str, object]") -> Self:
        return cls(
            candidate_url=str(entry.get("url") or ""),
            fits=bool(entry.get("fits")),
            reason=str(entry.get("reason") or ""),
        )


@dataclass(frozen=True)
class CreateOutcome:
    """What a create attempt actually did."""

    kind: Literal["created_new", "extended_existing", "external_conflict", "stale_snapshot"]
    issue_url: str = ""
    unjudged: tuple[str, ...] = field(default_factory=tuple)


def record_issue_judgment(
    *,
    draft: "IssueDraft",
    outcome: "CreateOutcome",
    decisions: "Sequence[CreateDecision]",
    live_urls: "Collection[str]",
    open_count: int,
) -> None:
    live_decisions = [decision for decision in decisions if decision.candidate_url in live_urls]
    lines = [f"{outcome.kind} {outcome.issue_url}: {len(live_urls)} candidates judged of {open_count} open"]
    for decision in live_decisions:
        verdict = "fits" if decision.fits else "rejected"
        reason = decision.reason.strip() or (
            "caller marked as fitting" if decision.fits else "caller supplied no rejection reason"
        )
        lines.append(f"{decision.candidate_url} {verdict}: {reason}")
    record_private_audit(
        forge=draft.forge or forge_from_url(outcome.issue_url),
        repo=draft.repo,
        action=f"{draft.action}_judgment",
        target=outcome.issue_url,
        text="\n".join(lines),
    )
