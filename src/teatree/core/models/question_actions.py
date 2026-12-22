"""Dedupe and answer helpers for durable owner action questions."""

import datetime as dt
from collections.abc import Callable, Collection, Mapping
from typing import TYPE_CHECKING, Self

from django.db import models, transaction
from django.db.models import Q, Value
from django.db.models.functions import Concat
from django.utils import timezone

from teatree.core.modelkit.answer_text import ORDER_KEY
from teatree.core.modelkit.card_option import Recommendation
from teatree.core.modelkit.owner_action import action_marker, is_owner_action_marker, read_action
from teatree.core.modelkit.owner_decision import (
    DESIGN_DECISIONS,
    HELD_PR_MARKER_PREFIX,
    PLANNING_MARKER,
    AdminDecision,
    admin_kept_decision,
    owner_decision,
    planning_marker_ticket_pk,
)
from teatree.core.modelkit.phases import phase_spellings
from teatree.core.modelkit.question_card import QuestionCard, match_action_option
from teatree.core.models.question_subject import dismissed_by_a_person, finished_subject_reason, may_ask_again
from teatree.core.models.question_text import question_fingerprint

#: The audit action of a card an agent settled with an admin's earlier answer to the same question.
COORDINATED_AUDIT_ACTION = "coordinated"

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
    from teatree.core.models.task import Task
    from teatree.core.models.ticket import Ticket

ACTION_OUTCOMES = ("carried_out", "declined", "refused")
RELEASED_MARKER_PREFIX = "released:"
AGE_CEILING_RESOLVER = "age_ceiling"
#: The audit action of an owner reply the card discussion holds because no coordinator is connected to answer it.
UNROUTED_AUDIT_ACTION = "reply_unrouted"
#: The audit action of a card an agent settled with a decision the owner recorded once.
RECORDED_RULE_ACTION = "recorded_rule"


def mark_stale(row: "DeferredQuestion", reason: str, *, resolver_id: str = "") -> bool:
    """Return whether this call dismissed a pending question and recorded its audit row.

    *resolver_id* names the automated resolver that decided it, so a sweep-driven dismissal is
    distinguishable from a human one in the audit trail.
    """
    model = type(row)
    with transaction.atomic():
        locked = model.objects.select_for_update().filter(
            pk=row.pk, answered_at__isnull=True, dismissed_at__isnull=True
        )
        if (current := locked.first()) is None:
            return False
        current.dismissed_at = timezone.now()
        current.dismissed_reason = reason
        current.resolved_via = model.ResolvedVia.STALE
        current.save(update_fields=["dismissed_at", "dismissed_reason", "resolved_via"])
        current.audits.create(action="dismissed", dismissed_reason=reason, resolver_id=resolver_id)
        row.dismissed_at, row.dismissed_reason, row.resolved_via = (
            current.dismissed_at,
            current.dismissed_reason,
            current.resolved_via,
        )
        return True


def mark_escalated(row: "DeferredQuestion", note: str) -> bool:
    """Stamp an age-backstop escalation on a still-pending *row*; ``True`` on the transition.

    The row stays queued: it only gains ``escalated_at``, a bumped ``escalation_count`` and an
    ``escalated`` audit row. A concurrent answer or escalation makes the observed row ineligible.
    """
    with transaction.atomic():
        locked = (
            type(row)
            .objects.select_for_update()
            .filter(
                pk=row.pk,
                answered_at__isnull=True,
                dismissed_at__isnull=True,
                escalated_at=row.escalated_at,
                escalation_count=row.escalation_count,
            )
        )
        if (current := locked.first()) is None:
            return False
        current.escalated_at = timezone.now()
        current.escalation_count += 1
        current.save(update_fields=["escalated_at", "escalation_count"])
        current.audits.create(action="escalated", note=note)
        row.escalated_at, row.escalation_count = current.escalated_at, current.escalation_count
        return True


def is_action_question(row: "DeferredQuestion") -> bool:
    return read_action(row.evidence) is not None


def delegated_refusal(row: "DeferredQuestion") -> str | None:
    """Why no agent may answer *row* for the owner, or ``None``; a row naming no decision names no limit of theirs."""
    if is_action_question(row):
        return "an action card needs the owner's own tap"
    decision = owner_decision(row.evidence.get("decision")) if isinstance(row.evidence, dict) else None
    if decision is not None and admin_kept_decision(decision):
        return f"a {decision.value} card is the owner's to decide, or a recorded owner grant's"
    return None


def owner_declined(row: "DeferredQuestion") -> bool:
    option = match_action_option(row.options_json, row.answer_text)
    picked_another = option is not None and not Recommendation.of(row.options_json).picks(option)
    return row.answered_by_an_admin and picked_another


def dismiss_kept_for_owner(row: "DeferredQuestion", *, direct_owner: bool, dispatched: bool) -> bool:
    if row.audience != row.Audience.ADMIN_QUESTION or direct_owner or finished_subject_reason(row):
        return False
    if dispatched:
        return True
    card = QuestionCard.from_row(row.evidence, row.options_json)
    return card is None or row.dedupe_marker.startswith(HELD_PR_MARKER_PREFIX) or admin_kept_decision(card.decision)


def action_marker_problem(card: QuestionCard | None, marker: str) -> str:
    """Why *marker* cannot be recorded: an owner-action marker belongs to the card that carries that action."""
    requested = card.action if card is not None else None
    matches = requested is not None and marker == action_marker(requested)
    if (requested is not None or is_owner_action_marker(marker)) and not matches:
        return "owner action markers are reserved for matching action cards"
    return ""


def reuse_held_question(
    held: "DeferredQuestion",
    proposed: "DeferredQuestion",
    *,
    action: bool,
    refresh_unmirrored: Callable[["DeferredQuestion", "DeferredQuestion"], bool] | None,
) -> "DeferredQuestion":
    if refresh_unmirrored is not None:
        refresh_unmirrored(held, proposed)
    parked_task = proposed.parked_task
    if action and parked_task is not None and held.parked_task_id != parked_task.pk:
        held.parked_task = parked_task
        held.save(update_fields=["parked_task"])
    return held


def open_planning_card_problem(
    cards: "QuerySet[DeferredQuestion]", decision: AdminDecision, marker: str, parked_task: "Task | None"
) -> str:
    """Why a planning run's design card waits: its ticket already has another planning card open, else ``""``.

    A planning card is one under a planning marker, or one a planning-phase task waits on. The same marker is the
    same ask, which its own dedupe hands back; a settled card no longer holds the ticket. A decision only the owner
    takes is never held back, since the run cannot carry on provisionally past it, but its open card holds the next.
    """
    if decision not in DESIGN_DECISIONS:
        return ""
    planning_task = parked_task is not None and parked_task.phase in phase_spellings("planning")
    if (planned := planning_marker_ticket_pk(marker)) is not None:
        ticket = str(planned)
    elif planning_task:
        ticket = str(parked_task.ticket_id)
    else:
        return ""
    opened = (
        cards.filter(audience=cards.model.Audience.ADMIN_QUESTION, answered_at__isnull=True, dismissed_at__isnull=True)
        .filter(
            Q(dedupe_marker__startswith=f"{PLANNING_MARKER}{ticket}:")
            | Q(parked_task__ticket_id=ticket, parked_task__phase__in=phase_spellings("planning"))
        )
        .exclude(dedupe_marker=marker)
        .first()
    )
    if opened is None:
        return ""
    return (
        f"this ticket's planning card #{opened.pk} is still open, and a planning run raises one card. "
        "Carry on with your recommended answer to this decision and mark it provisional in the plan: "
        f"the plan is redone on the answer to #{opened.pk}, and you may ask this then. "
        "To put several decisions in one card, list the others with your recommended answers in --proposed-text"
    )


def held_question(
    marked: "QuerySet[DeferredQuestion]", question: str, *, owner: bool, action: bool, subject: "Ticket | None" = None
) -> "DeferredQuestion | None":
    """The row under this marker that already asks *question*; *subject* is the ticket the new ask is about."""
    pending = marked.filter(answered_at__isnull=True, dismissed_at__isnull=True)
    if not owner:
        return pending.first()
    if action:
        if held := pending.filter(audience=marked.model.Audience.ADMIN_QUESTION).first():
            return held
        waiting = marked.filter(audience=marked.model.Audience.ADMIN_QUESTION, answered_at__isnull=False).exclude(
            audits__action__in=ACTION_OUTCOMES
        )
        if held := next((row for row in waiting if not owner_declined(row)), None):
            return held
        for internal in pending:
            internal.mark_stale("superseded by an owner question", resolver_id="record_owner_supersedes")
        return None
    fingerprint = question_fingerprint(question)
    for row in marked.filter(audience=marked.model.Audience.ADMIN_QUESTION):
        same_ask = question_fingerprint(row.question) == fingerprint
        if row.dismissed_at is None or (same_ask and not may_ask_again(row, subject)):
            return row
    for internal in pending:
        internal.mark_stale("superseded by an owner question", resolver_id="record_owner_supersedes")
    return None


class DeferredQuestionQuerySet(models.QuerySet["DeferredQuestion"]):
    def merge_evidence(self, values: Mapping[str, object]) -> None:
        """Add *values* to the evidence of each row in the set, keeping what it held."""
        for row in self:
            held = row.evidence if isinstance(row.evidence, dict) else {}
            self.filter(pk=row.pk).update(evidence={**held, **values})

    def about_merge_request(self, url: str) -> Self:
        """Rows whose card is about the merge request at *url*."""
        return self.filter(evidence__about__url=url)

    def composed(self) -> Self:
        """Rows whose owner-facing text a model wrote: the only ones that may be posted."""
        return self.filter(composed_at__isnull=False)

    def uncomposed(self) -> Self:
        """Rows whose text code built from a template: held back until the composer words them."""
        return self.filter(composed_at__isnull=True)

    def settled_by_order(self) -> Self:
        """Rows an admin settled with an order of their own words, which decides the card as much as an option does."""
        return self.filter(evidence__has_key=ORDER_KEY)

    def answered_without_deciding(self, answers: Collection[str]) -> Self:
        """Answered rows whose answer is neither one of *answers* given in Slack nor an admin's order."""
        decided = self.model.answered_by_admin(answers).values("pk")
        ordered = self.model.objects.settled_by_order().values("pk")
        return self.filter(answered_at__isnull=False).exclude(pk__in=decided).exclude(pk__in=ordered)

    def retired_by_age_ceiling(self) -> Self:
        """Rows the age backstop dismissed unanswered: a non-decision, so the signal they covered may be asked again."""
        return self.filter(
            dismissed_at__isnull=False, audits__action="dismissed", audits__resolver_id=AGE_CEILING_RESOLVER
        ).distinct()

    def release_markers(self) -> int:
        """Free these rows' dedupe markers so the signal they covered is asked again as a fresh question."""
        return self.update(dedupe_marker=Concat(Value(RELEASED_MARKER_PREFIX), "dedupe_marker"))

    def release_undecided(self, answers: Collection[str]) -> int:
        """Ask again after a non-decision: a reply that is not one of *answers*, or an age-ceiling retirement."""
        undecided = self.answered_without_deciding(answers).values("pk")
        aged = self.retired_by_age_ceiling().values("pk")
        return self.filter(models.Q(pk__in=undecided) | models.Q(pk__in=aged)).release_markers()

    def awaiting_action_outcome(self) -> Self:
        return (
            self.filter(
                audience=self.model.Audience.ADMIN_QUESTION,
                answered_at__isnull=False,
                evidence__has_key="action",
            )
            .exclude(audits__action__in=ACTION_OUTCOMES)
            .order_by("answered_at", "pk")
        )

    def owner_channel_answers(self, *kinds: AdminDecision) -> Self:
        """Owner-channel answers to a card of one of *kinds*, newest first; action cards and held waits aside."""
        return (
            self.filter(
                audience=self.model.Audience.ADMIN_QUESTION,
                answered_at__isnull=False,
                resolved_via__in=self.model.OWNER_CHANNELS,
                evidence__decision__in=[kind.value for kind in kinds],
            )
            .exclude(evidence__has_key="action")
            .exclude(dedupe_marker__startswith=HELD_PR_MARKER_PREFIX)
            .order_by("-answered_at", "-pk")
        )

    def owner_answers_on_ticket(self, ticket_id: int, *kinds: AdminDecision, since: dt.datetime | None = None) -> Self:
        answers = self.owner_channel_answers(*kinds).filter(
            Q(parked_task__ticket_id=ticket_id) | Q(task_session__ticket_id=ticket_id)
        )
        return answers if since is None else answers.filter(answered_at__gte=since)

    def reopen_unapplied(self, question_id: int) -> bool:
        """Put back to pending a card a person answered and no applier took, so an admin answers it; its trail stays."""
        reopened = self.filter(
            pk=question_id,
            answered_at__isnull=False,
            applied_at__isnull=True,
            resolved_via=self.model.ResolvedVia.PERSON,
        ).update(answered_at=None, answer_text="", resolved_via="")
        return reopened == 1

    def reopen_dismissed(self, question_id: int, *, reason: str, by: str) -> "DeferredQuestion | None":
        """Open again a card a person dismissed, with a ``reopened`` audit naming *by* and *reason*; else ``None``.

        Once reopened, its dismissal no longer settles a repeat of the card, and its answer is read in its own thread.
        """
        with transaction.atomic():
            row = self.select_for_update().filter(pk=question_id, answered_at__isnull=True).first()
            if row is None or not dismissed_by_a_person(row):
                return None
            row.dismissed_at, row.dismissed_reason, row.resolved_via = None, "", ""
            row.save(update_fields=["dismissed_at", "dismissed_reason", "resolved_via"])
            row.audits.create(action="reopened", note=reason, resolver_id=by)
        return row


class DeferredQuestionAuditQuerySet(models.QuerySet["DeferredQuestionAudit"]):
    def owner_answer(self, question: "DeferredQuestion") -> "DeferredQuestionAudit | None":
        """The answer an admin gave *question* in chat or signed in elsewhere; never a person's or a policy's."""
        by_an_admin = Q()
        for channel in sorted(question.ADMIN_ANSWER_CHANNELS):
            by_an_admin |= Q(resolver_id__startswith=f"{channel}:")
        return self.filter(by_an_admin, question=question, action="answered").order_by("-pk").first()

    def delegated(self, question: "DeferredQuestion", answer: str, stamp: Mapping[str, object], *, action: str) -> None:
        actor = stamp["actor"]
        self.create(
            question=question,
            action=action,
            answer_text=answer,
            note=str(stamp["rule"]),
            resolver_id=f"agent:{actor}" if actor else "",
        )
