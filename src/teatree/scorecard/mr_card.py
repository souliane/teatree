"""The card of one merge request: what its push-to-merge time was made of, computed once when it merged."""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from teatree.core.models import MergeAudit, MergeClear, RedMrFixAttempt, Ticket
from teatree.forge_client.github_pull_request import request_at
from teatree.scorecard.badges import Badge, mr_badges
from teatree.scorecard.classes import EXTERNAL, SCORED, CauseClass
from teatree.scorecard.constants import SCHEMA_VERSION
from teatree.scorecard.fold import Tag, fold
from teatree.scorecard.hand_work import chain_artifact_times, made_by_hand, ticket_engagements
from teatree.scorecard.inputs import stranded_rounds, task_facts
from teatree.utils.url_slug import pr_ref_from_url


@dataclass(frozen=True, slots=True)
class MrFacts:
    """What only the forge knows about one merge request."""

    url: str
    title: str
    merged_at: datetime
    version_times: tuple[datetime, ...]
    review_requested_at: datetime | None
    first_reviewer_action_at: datetime | None


@dataclass(frozen=True, slots=True)
class MrSummary:
    """The two facts of a stored merge request card the ticket card needs."""

    version_times: tuple[datetime, ...]
    review_wait: tuple[datetime, datetime] | None

    @classmethod
    def from_dict(cls, stored: dict[str, Any]) -> "MrSummary":
        wait = stored.get("review_wait")
        return cls(
            version_times=tuple(datetime.fromisoformat(str(moment)) for moment in stored.get("version_times") or []),
            review_wait=(datetime.fromisoformat(str(wait[0])), datetime.fromisoformat(str(wait[1]))) if wait else None,
        )


@dataclass(frozen=True, slots=True)
class MrCard:
    url: str
    title: str
    ticket_id: int
    pushed_at: datetime
    merged_at: datetime
    hours: dict[str, float]
    review_wait: tuple[datetime, datetime] | None
    version_times: tuple[datetime, ...]
    ci_red_heads: int
    rework_rounds: int
    head_moves_after_review: int
    cleared_to_merged_hours: float | None
    keystone_human_touches: int
    chain_by_hand: tuple[str, ...]

    @property
    def summary(self) -> MrSummary:
        return MrSummary(self.version_times, self.review_wait)

    @property
    def push_to_merge_hours(self) -> float:
        return (self.merged_at - self.pushed_at).total_seconds() / 3600

    @property
    def scored_hours(self) -> float:
        return sum(self.hours[cause] for cause in SCORED)

    def to_dict(self) -> dict[str, Any]:
        return {**self._fields(), "badges": self.badges()}

    def badges(self) -> list[list[Badge]]:
        """Built from the unrounded figures, so a badge reads what ``one_line`` reads."""
        unrounded = {
            "push_to_merge_hours": self.push_to_merge_hours,
            "hours": self.hours,
            "cleared_to_merged_hours": self.cleared_to_merged_hours,
        }
        return mr_badges({**self._fields(), **unrounded})

    def _fields(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA_VERSION,
            "line": self.one_line(),
            "url": self.url,
            "title": self.title,
            "ticket_id": self.ticket_id,
            "pushed_at": self.pushed_at.isoformat(),
            "merged_at": self.merged_at.isoformat(),
            "push_to_merge_hours": round(self.push_to_merge_hours, 2),
            "hours": {cause: round(hours, 2) for cause, hours in self.hours.items()},
            "scored_hours": round(self.scored_hours, 2),
            "review_wait": [moment.isoformat() for moment in self.review_wait] if self.review_wait else None,
            "version_times": [moment.isoformat() for moment in self.version_times],
            "ci_red_heads": self.ci_red_heads,
            "rework_rounds": self.rework_rounds,
            "head_moves_after_review": self.head_moves_after_review,
            "cleared_to_merged_hours": (
                None if self.cleared_to_merged_hours is None else round(self.cleared_to_merged_hours, 2)
            ),
            "keystone_human_touches": self.keystone_human_touches,
            "chain_by_hand": list(self.chain_by_hand),
        }

    def one_line(self) -> str:
        ref = pr_ref_from_url(self.url)
        name = (
            f"{ref.slug.rsplit('/', 1)[-1]}{'#' if ref.host_kind == 'github' else '!'}{ref.pr_id}" if ref else self.url
        )
        external = sum(self.hours[cause] for cause in EXTERNAL)
        cleared = (
            "n/a (merged outside the keystone)"
            if self.cleared_to_merged_hours is None
            else f"{self.cleared_to_merged_hours:.1f} h"
        )
        return (
            f"Scorecard MR {name}: push to merge {self.push_to_merge_hours:.1f} h "
            f"(factory {self.hours[CauseClass.FACTORY]:.1f}, own infra {self.hours[CauseClass.OWN_INFRA]:.1f}, "
            f"review wait {self.hours[CauseClass.EXTERNAL_REVIEW]:.1f}, external {external:.1f}, "
            f"unclassified {self.hours[CauseClass.UNCLASSIFIED]:.1f}); "
            f"{self.ci_red_heads} CI-red heads; {self.rework_rounds} fix rounds; "
            f"{self.head_moves_after_review} head moves after review; cleared to merged {cleared}; "
            f"{self.keystone_human_touches} keystone human touches; {len(self.chain_by_hand)} chain artifacts by hand."
        )


def read_facts(url: str, *, ours: Collection[str], review_requested_at: datetime | None) -> MrFacts:
    """The forge reads behind one card: the merge time, the pushes, and the first reviewer action."""
    merge_request = request_at(url)
    detail = merge_request.detail()
    merged_at = datetime.fromisoformat(str(detail["merged_at"]))
    versions = tuple(sorted(datetime.fromisoformat(str(version["created_at"])) for version in merge_request.versions()))
    return MrFacts(
        url=url,
        title=str(detail.get("title") or ""),
        merged_at=merged_at,
        version_times=versions,
        review_requested_at=review_requested_at,
        first_reviewer_action_at=min(merge_request.reviewer_action_times(ours=ours), default=None),
    )


def build_mr_card(*, ticket: Ticket, facts: MrFacts) -> MrCard:
    pushed_at = min(facts.version_times, default=facts.merged_at)
    waiting = (
        (facts.review_requested_at, min(facts.first_reviewer_action_at or facts.merged_at, facts.merged_at))
        if facts.review_requested_at
        else None
    )
    tasks = task_facts(ticket.pk)
    tags = [Tag(e.start, e.end or facts.merged_at, CauseClass.FACTORY, "task") for e in ticket_engagements(ticket.pk)]
    tags.extend(
        Tag(round_.start, round_.end, CauseClass.FACTORY, "stranded")
        for round_ in stranded_rounds(tasks, facts.version_times, facts.merged_at)
    )
    if waiting is not None and waiting[0] < waiting[1]:
        tags.append(Tag(waiting[0], waiting[1], CauseClass.EXTERNAL_REVIEW, "review wait"))
    else:
        waiting = None
    hours = fold(pushed_at, facts.merged_at, tags, pr_opened_at=pushed_at)
    reference = facts.first_reviewer_action_at
    moves = sum(1 for moment in facts.version_times if reference is not None and moment > reference)
    attempts = RedMrFixAttempt.objects.filter(pr_url=facts.url)
    ref = pr_ref_from_url(facts.url)
    clears = (
        MergeClear.objects.filter(slug=ref.slug, pr_id=ref.pr_id).order_by("-issued_at")
        if ref
        else MergeClear.objects.none()
    )
    audit = MergeAudit.objects.filter(clear__in=clears).order_by("-merged_at").first()
    hands = [MergeClear.ActorKind.OWNER, MergeClear.ActorKind.HAND_SESSION]
    return MrCard(
        url=facts.url,
        title=facts.title,
        ticket_id=ticket.pk,
        pushed_at=pushed_at,
        merged_at=facts.merged_at,
        hours={cause.value: hours[cause] for cause in CauseClass},
        review_wait=waiting,
        version_times=facts.version_times,
        ci_red_heads=attempts.filter(kind=RedMrFixAttempt.Kind.CI_RED).values("head_sha").distinct().count(),
        rework_rounds=attempts.count(),
        head_moves_after_review=moves,
        cleared_to_merged_hours=(
            (audit.merged_at - audit.clear.issued_at).total_seconds() / 3600 if audit is not None else None
        ),
        keystone_human_touches=sum(
            1 for clear in clears if clear.actor_kind in hands or clear.expedite_authorizer or clear.human_authorizer
        ),
        chain_by_hand=tuple(made_by_hand(chain_artifact_times(ticket), ticket_engagements(ticket.pk))),
    )
