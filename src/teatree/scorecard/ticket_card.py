"""The card of one ticket: its elapsed time split into classes, and how much of its path was spent going back."""

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from teatree.core.models import PullRequest, Ticket
from teatree.core.models.transition import TicketTransition
from teatree.scorecard.attribution import HUMAN_TOUCH_KINDS, failure_class
from teatree.scorecard.classes import EXTERNAL, SCORED, CauseClass
from teatree.scorecard.constants import MR_KEY, SCHEMA_VERSION
from teatree.scorecard.fold import Tag, fold
from teatree.scorecard.hand_work import hand_cancels, hand_clearances
from teatree.scorecard.inputs import (
    Stranded,
    TaskFact,
    admission_tags,
    annotated_tags,
    owner_answers,
    park_tags,
    question_tags,
    spend,
    stranded_rounds,
    task_facts,
    working_hours,
)
from teatree.scorecard.moves import MoveKind, StateMove, state_moves
from teatree.scorecard.mr_card import MrSummary


@dataclass(frozen=True, slots=True)
class TicketCard:
    ticket_id: int
    number: str
    window_start: datetime
    window_end: datetime
    hours: dict[str, float]
    working_hours: float
    tasks: int
    failed: int
    failures: dict[str, int]
    failure_classes: dict[str, int]
    moves: tuple[StateMove, ...]
    stranded: tuple[Stranded, ...]
    human_touches: tuple[dict[str, Any], ...]
    cost_usd: float
    cost_estimated_share: float = 0.0
    tokens: int = 0

    @property
    def elapsed_hours(self) -> float:
        return (self.window_end - self.window_start).total_seconds() / 3600

    @property
    def scored_hours(self) -> float:
        return sum(self.hours[cause] for cause in SCORED)

    @property
    def backward(self) -> int:
        return sum(move.kind is MoveKind.BACKWARD for move in self.moves)

    @property
    def repeated(self) -> int:
        return sum(move.kind is MoveKind.REPEATED for move in self.moves)

    @property
    def stranded_hours(self) -> float:
        """Hours any finished round waited unseen by the forge; overlapping waits count once."""
        total = 0.0
        reached = None
        for each in sorted(self.stranded, key=lambda stranded: stranded.start):
            start = each.start if reached is None else max(each.start, reached)
            if each.end > start:
                total += (each.end - start).total_seconds() / 3600
            reached = each.end if reached is None else max(reached, each.end)
        return total

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA_VERSION,
            "line": self.one_line(),
            "ticket_id": self.ticket_id,
            "number": self.number,
            "window_start": self.window_start.isoformat(),
            "window_end": self.window_end.isoformat(),
            "elapsed_hours": round(self.elapsed_hours, 2),
            "hours": {cause: round(hours, 2) for cause, hours in self.hours.items()},
            "scored_hours": round(self.scored_hours, 2),
            "working_hours": round(self.working_hours, 2),
            "tasks": self.tasks,
            "failed": self.failed,
            "failures": self.failures,
            "failure_classes": self.failure_classes,
            "backward": self.backward,
            "repeated": self.repeated,
            "moves": [
                {"at": m.at.isoformat(), "from": m.from_state, "to": m.to_state, "trigger": m.trigger, "kind": m.kind}
                for m in self.moves
                if m.kind is not MoveKind.FORWARD
            ],
            "stranded": [
                {"task_id": s.task_id, "from": s.start.isoformat(), "to": s.end.isoformat(), "hours": round(s.hours, 2)}
                for s in self.stranded
            ],
            "stranded_hours": round(self.stranded_hours, 2),
            "human_touches": list(self.human_touches),
            "cost_usd": round(self.cost_usd, 2),
            "cost_estimated_share": round(self.cost_estimated_share, 2),
            "tokens": self.tokens,
        }

    def one_line(self) -> str:
        external = sum(self.hours[cause] for cause in EXTERNAL)
        return (
            f"Scorecard ticket #{self.number}: factory {self.hours[CauseClass.FACTORY]:.1f} h scored "
            f"(own infra {self.hours[CauseClass.OWN_INFRA]:.1f} h), external {external:.1f} h, "
            f"unclassified {self.hours[CauseClass.UNCLASSIFIED]:.1f} h, elapsed {self.elapsed_hours:.1f} h; "
            f"{self.tasks} tasks, {self.failed} failed; {self.backward} back, {self.repeated} repeated moves; "
            f"{len(self.stranded)} stranded ({self.stranded_hours:.1f} h); {len(self.human_touches)} human touches."
        )


def _pr_opened_at(moves: Sequence[StateMove], versions: Sequence[datetime]) -> datetime | None:
    opened = [move.at for move in moves if move.to_state in {Ticket.State.PR_OPENED, Ticket.State.REVIEW_REQUESTED}]
    return min([*opened, *versions], default=None)


def _touches(ticket_id: int, tasks: Sequence[TaskFact], start: datetime, end: datetime) -> tuple[dict[str, Any], ...]:
    touches: list[dict[str, Any]] = [
        {"kind": "cancelled", "task_id": task.id} for task in tasks if task.failure_kind in HUMAN_TOUCH_KINDS
    ]
    touches.extend({"kind": "hand_recorded_task", "task_id": task.id} for task in tasks if task.by_hand)
    touches.extend({"kind": "owner_answer", "question_id": pk} for pk in owner_answers(ticket_id))
    touches.extend({"kind": "hand_clearance", "clear_id": pk} for pk in hand_clearances(ticket_id))
    cancels = hand_cancels(ticket_id, start, end)
    already = sum(touch["kind"] == "cancelled" for touch in touches)
    touches.extend({"kind": "hand_cancel"} for _ in range(max(cancels - already, 0)))
    return tuple(touches)


def lifetime_start(ticket_id: int, tasks: Sequence[TaskFact]) -> datetime | None:
    """The ticket's first moment: its first task, else its first state move; None before either exists."""
    created = [task.created_at for task in tasks if task.created_at is not None]
    if created:
        return min(created)
    first_move = TicketTransition.objects.filter(ticket_id=ticket_id).order_by("created_at").first()
    return first_move.created_at if first_move else None


def lifetime_end(ticket: Ticket, now: datetime, *, merge_time: Callable[[str], datetime]) -> datetime:
    """The ticket's last moment once it merged: its merge requests' last merge, as carded or read by *merge_time*.

    A merged ticket with no merge request on record closes on its move to merged; one not merged yet on *now*.
    """
    merge = (
        TicketTransition.objects.filter(ticket_id=ticket.pk, to_state=Ticket.State.MERGED)
        .order_by("-created_at")
        .first()
    )
    if merge is None:
        return now
    stored: dict[str, Any] = (ticket.extra or {}).get(MR_KEY) or {}
    merged = list(ticket.pull_requests.filter(state=PullRequest.State.MERGED).values_list("url", flat=True))
    if not merged:
        return merge.created_at
    return max(
        datetime.fromisoformat(str(stored[url]["merged_at"])) if isinstance(stored.get(url), dict) else merge_time(url)
        for url in merged
    )


def build_ticket_card(ticket: Ticket, *, merged_at: datetime, mr_cards: Sequence[MrSummary]) -> TicketCard:
    tasks = task_facts(ticket.pk)
    start = lifetime_start(ticket.pk, tasks) or merged_at
    versions = tuple(sorted(moment for card in mr_cards for moment in card.version_times))
    moves = state_moves(ticket.pk)
    stranded = stranded_rounds(tasks, versions, merged_at)
    tags = [
        *park_tags(ticket.pk, tasks, merged_at),
        *admission_tags(tasks, merged_at),
        *question_tags(ticket.pk, merged_at),
        *annotated_tags(ticket),
        *(Tag(each.start, each.end, CauseClass.FACTORY, "stranded") for each in stranded),
        *(
            Tag(card.review_wait[0], card.review_wait[1], CauseClass.EXTERNAL_REVIEW, "review wait")
            for card in mr_cards
            if card.review_wait
        ),
    ]
    hours = fold(start, merged_at, tags, pr_opened_at=_pr_opened_at(moves, versions))
    failed = [task for task in tasks if task.status == "failed"]
    spent = spend(ticket.pk)
    return TicketCard(
        ticket_id=ticket.pk,
        number=ticket.ticket_number,
        window_start=start,
        window_end=merged_at,
        hours={cause.value: hours[cause] for cause in CauseClass},
        working_hours=working_hours(ticket.pk, start, merged_at),
        tasks=len(tasks),
        failed=len(failed),
        failures=dict(Counter(task.failure_kind or "unrecorded" for task in failed)),
        failure_classes=dict(Counter(failure_class(task.failure_kind or "unrecorded").value for task in failed)),
        moves=moves,
        stranded=tuple(stranded),
        human_touches=_touches(ticket.pk, tasks, start, merged_at),
        cost_usd=spent.cost_usd,
        cost_estimated_share=spent.estimated_share,
        tokens=spent.tokens,
    )
