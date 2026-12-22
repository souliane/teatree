"""One dedup/self-resolve/compose-and-record surface for a new owner-card situation.

Given structured facts about a situation, :func:`raise_card` tries to decide
the situation needs no card at all (a registered, deterministic
self-resolver), and only on a miss dispatches a short-lived agent to compose
the owner-facing text from those same facts — never a hand-rolled template.

Four steps, in order, each a reason the caller should do NO further work this
tick:

0. **Coordinator fence.** A card raised for a running task (``EscalationFacts.task``) first becomes a
    request to the coordinator and returns :class:`Held`. Once that request settles unanswered, the same
    card is raised through steps 1 to 3 and says so. With no coordinator running at the call and none
    started one minute later, the card is raised then and says the coordinator was down. A kind an admin keeps
    (``ADMIN_KEPT_DECISIONS``) skips the fence.
1. **Dedup-check.** An existing live ``DeferredQuestion`` for this
    ``dedupe_marker``, or an ``EscalationRequest`` whose composing ``Task`` is
    still in flight (or already past the retry ceiling) → :class:`Held`.
2. **Self-resolve.** A registered :data:`SELF_RESOLVERS` entry for the
    situation's kind answers a reason → :class:`SelfResolved`; nothing is
    recorded, ever.
3. **Compose-then-record.** A durable ``EscalationRequest`` row is created and
    a composing ``Task`` dispatched at phase ``"escalation_composing"`` →
    :class:`Dispatched`. The caller never blocks on it: the Task's own
    completion path (``teatree.agents.reactive_envelope_recorders``) composes
    the question/why text and calls the existing, unchanged
    ``DeferredQuestion.record()`` — the validate/dedupe/persist contract is
    untouched.

The ``pending-pr-stuck`` situation is the one wired through this module; every
other ``DeferredQuestion.record()`` call site records its own card directly.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import TypedDict

from django.db import transaction

from teatree.core.answering.escalation import (
    FENCED_CARD_KEY,
    framed_request,
    reach_coordinator,
    record_request,
    settled_unanswered,
)
from teatree.core.factory.phase_task_mint import create_phase_task
from teatree.core.modelkit.owner_decision import ADMIN_KEPT_DECISIONS, AdminDecision
from teatree.core.modelkit.phases import ESCALATION_COMPOSING_PHASE
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import DeferredQuestion, EscalationRequest, Task, Ticket
from teatree.core.models.pending_pull_request import KEEP_TRYING, STOP_REMINDING
from teatree.core.models.ticket_wanted_record import LEAVE_PARKED, WORK_ANYWAY


class SituationKind(StrEnum):
    """One registered situation shape — the key both :data:`SELF_RESOLVERS` and :data:`CARD_OPTIONS` share."""

    PENDING_PR_STUCK = "pending-pr-stuck"
    TICKET_NOT_WANTED = "ticket-not-wanted"


@dataclass(frozen=True, slots=True)
class EscalationFacts:
    """Structured facts about ONE situation — never pre-built text.

    ``checked``/``blocker``/``subject`` mirror :class:`QuestionCard`'s own
    fields of the same name; ``ticket`` is which ticket's lane composes and
    dispatches this (never inferred inside :func:`raise_card`); ``task`` is the
    running task whose need this is, whose card waits for the coordinator first.
    """

    situation_kind: SituationKind
    dedupe_marker: str
    checked: tuple[str, ...]
    blocker: str
    subject: str
    ticket: Ticket
    task: Task | None = None


@dataclass(frozen=True, slots=True)
class Held:
    """A card for this situation is already pending, in flight, past the retry ceiling or held for the coordinator."""


@dataclass(frozen=True, slots=True)
class SelfResolved:
    """The situation decided itself; nothing was recorded."""

    reason: str


@dataclass(frozen=True, slots=True)
class Dispatched:
    """A composing ``Task`` was created (or re-dispatched) for this request."""

    task: Task


type RaiseCardOutcome = Held | SelfResolved | Dispatched

#: ``EscalationFacts`` plus the call's own ``private_context`` — the self-resolver
#: needs both (e.g. the pending-pr resolver reads ``repo_path`` from the context,
#: never carried on ``EscalationFacts`` itself, which is shared facts shown on the card).
Resolver = Callable[[EscalationFacts, Mapping[str, object]], str | None]


def _pending_pr_self_resolve(_facts: EscalationFacts, private_context: Mapping[str, object]) -> str | None:
    """The checkout-existence half of ``checks_pending_pr.py``'s remedy, read from the caller's own context.

    The heavier half — whether a real merge would conflict — is NOT
    self-resolvable: it still needs a human rebase decision, so it falls
    through to compose-then-record. ``revert_risk`` is already computed by the
    caller (:func:`~teatree.core.worktree.branch_landed.assess_revert_risk`,
    imported there, not here) and carried in ``private_context`` — this
    resolver never recomputes it.
    """
    repo_path = str(private_context.get("repo_path") or "")
    if repo_path and not Path(repo_path).exists():
        return "The checkout is gone, so the next dispatch drain retires this obligation on its own."
    return None


#: One deterministic resolver per situation kind — DATA, not a ``ConfigSetting``
#: (architecture-design check 10): a situation a resolver proves does not need the
#: owner is removed from the card-raising path entirely, never merely throttled.
SELF_RESOLVERS: dict[SituationKind, Resolver] = {
    SituationKind.PENDING_PR_STUCK: _pending_pr_self_resolve,
}


#: The options the owner is offered, fixed per situation kind — never composed by
#: the model, because ``discharge_stopped`` matches :data:`STOP_REMINDING` verbatim.
CARD_OPTIONS: dict[SituationKind, tuple[CardOption, ...]] = {
    SituationKind.PENDING_PR_STUCK: (
        CardOption(KEEP_TRYING, "I continue trying to open the pull request.", recommended=True),
        CardOption(STOP_REMINDING, "I retire this reminder and leave the branch untouched."),
    ),
    SituationKind.TICKET_NOT_WANTED: (
        CardOption(LEAVE_PARKED, "I start no work on this ticket.", recommended=True),
        CardOption(WORK_ANYWAY, "I expedite the ticket and queue its planning task."),
    ),
}


def _dispatch(ticket: Ticket, subject: str) -> Task:
    return create_phase_task(
        ticket,
        phase=ESCALATION_COMPOSING_PHASE,
        agent_id="escalation-composer",
        reason=f"Compose an owner card for {subject}",
    )


class _StoredFacts(TypedDict):
    checked: list[str]
    blocker: str
    subject: str


def _stored_facts(facts: EscalationFacts) -> _StoredFacts:
    return {"checked": list(facts.checked), "blocker": facts.blocker, "subject": facts.subject}


def _in_flight_request(dedupe_marker: str) -> EscalationRequest | None:
    return (
        EscalationRequest.objects.filter(dedupe_marker=dedupe_marker, status=EscalationRequest.Status.PENDING)
        .select_related("task", "ticket")
        .order_by("-pk")
        .first()
    )


def _ticket_already_composing(ticket: Ticket) -> bool:
    """Another PENDING request on this ticket already owns the one in-flight composing Task.

    ``create_phase_task`` dedupes the TASK per ``(ticket, phase)``, but each caller still
    writes its own ``EscalationRequest`` row — so two distinct markers on one ticket would
    otherwise both bind to the SAME shared Task, and the recorder's ``.first()`` lookup
    would only ever settle one of them. A multi-repo ticket raising two situations in one
    tick is the real case this guards.
    """
    return Task.objects.filter(
        ticket=ticket, phase=ESCALATION_COMPOSING_PHASE, status__in=Task.Status.active()
    ).exists()


def _is_held(request: EscalationRequest) -> bool:
    """Its composing Task is still active, or the last attempt failed less than an hour ago.

    Reaching the attempt ceiling does not stop the retries: the doctor goes red and
    the request keeps trying once an hour, so a composer that recovers is not shut out for good.
    """
    task = request.task
    if task is not None and task.status not in Task.Status.terminal():
        return True
    return not request.retry_is_due()


def held_markers(markers: Iterable[str]) -> frozenset[str]:
    """The subset of *markers* :func:`raise_card` would currently answer ``Held`` for, batched.

    Mirrors the in-flight half of :func:`raise_card`'s own dedup-check (not its
    ``DeferredQuestion`` half, which a caller already batches itself — see
    ``stuck_pr_notice.ask_owner_about_stuck_prs``). One query regardless of how many
    markers are overdue, so a caller filtering a backlog before calling :func:`raise_card`
    per row stays O(1) in steady state instead of paying ``raise_card``'s own query per
    already-in-flight row. Approximate by design: a marker this misses still gets a
    correct ``Held`` from :func:`raise_card` itself, at the cost of one extra query.
    """
    requests = EscalationRequest.objects.filter(
        dedupe_marker__in=list(markers), status=EscalationRequest.Status.PENDING
    ).select_related("task")
    return frozenset(request.dedupe_marker for request in requests if _is_held(request))


_COORDINATOR_UNANSWERED = "The coordinator was asked first and did not answer in time."
_COORDINATOR_DOWN = "The coordinator was down when the task asked."


class _HeldSituation(_StoredFacts):
    situation_kind: str
    dedupe_marker: str
    ticket: int
    decision: str
    private_context: Mapping[str, object]


def _held_payload(facts: EscalationFacts, decision: AdminDecision, context: Mapping[str, object]) -> _HeldSituation:
    return {
        "situation_kind": facts.situation_kind.value,
        "dedupe_marker": facts.dedupe_marker,
        "checked": list(facts.checked),
        "blocker": facts.blocker,
        "subject": facts.subject,
        "ticket": facts.ticket.pk,
        "decision": decision.value,
        "private_context": dict(context),
    }


def _request_text(facts: EscalationFacts) -> str:
    checked = " ".join(facts.checked)
    return f"A running task needs the owner's decision on {facts.subject}. Blocked: {facts.blocker} Checked: {checked}"


def _lifting_fact(*, coordinator_down: bool) -> str:
    return _COORDINATOR_DOWN if coordinator_down else _COORDINATOR_UNANSWERED


def _lifted(card: QuestionCard, *, coordinator_down: bool) -> QuestionCard:
    return replace(card, checked=(_lifting_fact(coordinator_down=coordinator_down), *card.checked))


def _hold(task: Task, *, decision: AdminDecision, dedupe_marker: str, summary: str, held: Mapping[str, object]) -> bool:
    if (
        task.status != Task.Status.CLAIMED
        or decision in ADMIN_KEPT_DECISIONS
        or settled_unanswered(task, dedupe_marker)
    ):
        return False
    row = record_request(task, kind=decision.value, message=summary, fenced_card=held)
    reach_coordinator(
        task.ticket.overlay,
        ticket_id=task.ticket_id,
        event_id=f"escalation:{row.pk}",
        message=framed_request(row, task),
    )
    return True


def _waits_for_the_coordinator(facts: EscalationFacts, decision: AdminDecision, context: Mapping[str, object]) -> bool:
    return facts.task is not None and _hold(
        facts.task,
        decision=decision,
        dedupe_marker=facts.dedupe_marker,
        summary=_request_text(facts),
        held=_held_payload(facts, decision, context),
    )


def hold_task_card(task: Task, question: str, card: QuestionCard, *, dedupe_marker: str) -> bool:
    """Whether *card*, as its task wrote it, now waits for the coordinator; ``False`` means record it at once."""
    if any(_lifted(card, coordinator_down=down).problems(question) for down in (False, True)):
        return False
    held = {
        "dedupe_marker": dedupe_marker,
        "decision": card.decision.value,
        "question": question,
        "card": {"evidence": card.to_evidence(), "options_json": card.options_json()},
    }
    return _hold(task, decision=card.decision, dedupe_marker=dedupe_marker, summary=question, held=held)


def raise_held_card(request: DeferredQuestion, *, coordinator_down: bool = False) -> None:
    """The card *request* held, raised now; it says the coordinator let its deadline pass or was down."""
    held = request.evidence["escalation"][FENCED_CARD_KEY]
    task = request.parked_task
    if (original := held.get("card")) is not None and (
        card := QuestionCard.from_row(original["evidence"], original["options_json"])
    ):
        DeferredQuestion.record(
            held["question"],
            dedupe_marker=held["dedupe_marker"],
            card=_lifted(card, coordinator_down=coordinator_down),
            parked_task=task,
            task_session=task.session if task is not None else None,
            composed=True,
        )
        return
    facts = EscalationFacts(
        situation_kind=SituationKind(held["situation_kind"]),
        dedupe_marker=held["dedupe_marker"],
        checked=(_lifting_fact(coordinator_down=coordinator_down), *held["checked"]),
        blocker=held["blocker"],
        subject=held["subject"],
        ticket=Ticket.objects.get(pk=held["ticket"]),
        task=task,
    )
    raise_card(facts, decision=AdminDecision(held["decision"]), private_context=held["private_context"])


def raise_card(
    facts: EscalationFacts,
    *,
    decision: AdminDecision,
    private_context: Mapping[str, object] | None = None,
) -> RaiseCardOutcome:
    """Dedup, self-resolve, or compose-and-record — see the module docstring for the three steps."""
    context = dict(private_context or {})

    if DeferredQuestion.objects.filter(dedupe_marker=facts.dedupe_marker).exists() or _waits_for_the_coordinator(
        facts, decision, context
    ):
        return Held()

    existing = _in_flight_request(facts.dedupe_marker)
    if existing is not None:
        existing.count_failed_task()
        if _is_held(existing) or _ticket_already_composing(facts.ticket):
            return Held()
        task = _dispatch(facts.ticket, facts.subject)
        existing.task, existing.facts = task, _stored_facts(facts)
        existing.save(update_fields=["task", "facts"])
        return Dispatched(task)

    resolver = SELF_RESOLVERS.get(facts.situation_kind)
    if resolver is not None and (reason := resolver(facts, context)) is not None:
        return SelfResolved(reason)

    if _ticket_already_composing(facts.ticket):
        return Held()

    with transaction.atomic():
        request = EscalationRequest.objects.create(
            situation_kind=facts.situation_kind.value,
            dedupe_marker=facts.dedupe_marker,
            facts=_stored_facts(facts),
            decision=decision.value,
            private_context=context,
            ticket=facts.ticket,
        )
        task = _dispatch(facts.ticket, facts.subject)
        request.task = task
        request.save(update_fields=["task"])
    return Dispatched(task)


__all__ = [
    "CARD_OPTIONS",
    "KEEP_TRYING",
    "LEAVE_PARKED",
    "SELF_RESOLVERS",
    "STOP_REMINDING",
    "WORK_ANYWAY",
    "Dispatched",
    "EscalationFacts",
    "Held",
    "RaiseCardOutcome",
    "SelfResolved",
    "SituationKind",
    "held_markers",
    "hold_task_card",
    "raise_card",
    "raise_held_card",
]
