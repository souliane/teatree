"""Withdraw a pending question whose trigger has healed before anything surfaces it.

Each :data:`HEAL_CHECKS` entry maps a batch of pending rows to the ones it can PROVE
healed, with a reason. Positive-only: short of proof a row stays pending. The name is
the audit's resolver id, shared with the tick sweep in :mod:`teatree.loop.question_drain`.

A row whose text fails the plain-language checks is WITHHELD instead: moved off the owner
queue with an audit row, and asked again as a card under the same marker.
"""

import hashlib
import importlib
import json
import re
from collections import defaultdict
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, NoReturn

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.db.models import Q

from teatree.core.answering.question_coordinator import coordinate_pending
from teatree.core.asking.heal_proof import HealCheck, proved_healed
from teatree.core.gates.e2e_waiver import bound_waiver, read_waiver_head
from teatree.core.modelkit.card_composition import FIELDS as _COMPOSITION_FIELDS
from teatree.core.modelkit.card_composition import investigation_hold
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models.bot_ping import BotPing
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit, DeferredQuestionError
from teatree.core.models.e2e_bypass import E2EBypassApproval
from teatree.core.models.loop import Loop
from teatree.core.models.question_repeat import decision_identity, reconcile_folded_answers
from teatree.core.models.question_subject import finished_subject_reason
from teatree.core.models.question_text import FOLDED_INTO
from teatree.core.models.question_withheld import WITHHELD_ACTION
from teatree.core.models.task_phase_disposition import phase_wedges_healed
from teatree.core.models.ticket_dm_thread import TicketDmPost
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.owner_dm.question_ticket import single_question_ticket_id
from teatree.core.owner_question_message import render_text
from teatree.core.provision.failure_question import provision_failures_healed
from teatree.utils.command_redaction import redact_secrets

if TYPE_CHECKING:
    from teatree.core.models.session import Session
    from teatree.core.models.task import Task

_WITHHELD_RESOLVER = "owner_card_check"


def finished_owner_subjects(rows: Sequence[DeferredQuestion]) -> dict[int, str]:
    owner = DeferredQuestion.Audience.ADMIN_QUESTION
    return {row.pk: reason for row in rows if row.audience == owner and (reason := finished_subject_reason(row))}


def obsolete_waivers(rows: Sequence[DeferredQuestion]) -> dict[int, str]:
    healed: dict[int, str] = {}
    for row in rows:
        if row.audience != row.Audience.ADMIN_QUESTION or not (subject := bound_waiver(row)):
            continue
        ticket, head = subject
        if E2EBypassApproval.allowed_row_exists(ticket, head, used_counts=True):
            healed[row.pk] = "the browser check was already waived for this commit"
        elif (reading := read_waiver_head(ticket, head)).stale:
            healed[row.pk] = reading.stale
        elif reading.current and (inputs := ticket.e2e_gate_inputs()) and inputs.evidence_serves_at(head):
            healed[row.pk] = "the browser check for this commit is already satisfied"
    return healed


_TICK_TIMEOUT_MARKER = re.compile(r"^loop-tick-timeout loop=(?P<loop>.+)$")


def tick_timeouts_healed(rows: Sequence[DeferredQuestion]) -> dict[int, str]:
    """Tick-timeout rows whose loop has since completed a tick: only a completed tick resets the kill count."""
    named = {row.pk: match["loop"] for row in rows if (match := _TICK_TIMEOUT_MARKER.match(row.dedupe_marker))}
    completed = set(
        Loop.objects.filter(name__in=set(named.values()), consecutive_deadline_kills=0).values_list("name", flat=True)
    )
    return {pk: f"a tick of loop {name!r} has since completed" for pk, name in named.items() if name in completed}


HALT_LANE_RECOVERED = "halt_lane_recovered"


def overlay_recovered_halts(rows: Sequence[DeferredQuestion]) -> dict[int, str]:
    """The halt cards the first overlay offering a ``recovered_halts`` hook proves recovered; none without one."""
    try:
        hooks = (overlay.recovered_halts for overlay in get_all_overlays().values())
        hook = next((hook for hook in hooks if hook is not None), None)
    except ImproperlyConfigured:
        return {}
    return {} if hook is None else hook(rows)


HEAL_CHECKS: tuple[tuple[str, HealCheck], ...] = (
    ("provision_healed", provision_failures_healed),
    ("phase_wedge_healed", phase_wedges_healed),
    ("subject_terminal", finished_owner_subjects),
    ("waiver_obsolete", obsolete_waivers),
    ("tick_timeout_healed", tick_timeouts_healed),
    (HALT_LANE_RECOVERED, overlay_recovered_halts),
)


def _fold_key(row: DeferredQuestion) -> tuple[object, ...]:
    if not row.is_pending or row.audience != row.Audience.ADMIN_QUESTION or not isinstance(row.evidence, dict):
        return ()
    card = QuestionCard.from_row(row.evidence, row.options_json)
    if card is None or card.action or not card.subject_key():
        return ()
    ticket = single_question_ticket_id(row)
    scope = (
        (row.dedupe_marker, row.task_session_id, row.session_id, row.tool_use_id, row.run_id, row.generation)
        if ticket is None
        else (ticket,)
    )
    details = {
        key: value for key, value in row.evidence.items() if key not in {*_COMPOSITION_FIELDS, *card.to_evidence()}
    }
    return (
        scope,
        decision_identity(row, card),
        json.dumps(details, sort_keys=True),
    )


def fold_pending_cards(rows: Iterable[DeferredQuestion]) -> set[int]:
    groups: dict[tuple[object, ...], set[int]] = defaultdict(set)
    for row in rows:
        if key := _fold_key(row):
            groups[key].add(row.pk)
    folded: set[int] = set()
    for key, ids in groups.items():
        if len(ids) == 1:
            continue
        with transaction.atomic():
            locked = DeferredQuestion.pending().select_for_update().filter(pk__in=ids).order_by("pk")
            same = [row for row in locked if _fold_key(row) == key]
            if same:
                keeper = next((row for row in same if row.slack_ts), same[0])
                reason = f"question {keeper.pk} already asks for this decision"
                for row in same:
                    if row != keeper and row.mark_stale(reason, resolver_id="subject_fold"):
                        folded.add(row.pk)
                        aliases = DeferredQuestion.objects.filter(
                            evidence__folded_into=row.pk, answered_at__isnull=True
                        )
                        (aliases | DeferredQuestion.objects.filter(pk=row.pk)).merge_evidence({FOLDED_INTO: keeper.pk})
    return folded


def withdraw_healed(rows: Iterable[DeferredQuestion]) -> list[DeferredQuestion]:
    """Dismiss every healed row as stale and return the rest, in order."""
    live = list(rows)
    for name, check in HEAL_CHECKS:
        healed = proved_healed(name, check, live)
        for row in live:
            if (reason := healed.get(row.pk)) is not None:
                row.mark_stale(reason, resolver_id=name)
        live = [row for row in live if row.pk not in healed]
    live = coordinate_pending(live)
    folded = fold_pending_cards(live)
    return [row for row in live if row.pk not in folded]


def live_owner_questions() -> list[DeferredQuestion]:
    """The pending owner-audience backlog, healed or finished rows withdrawn."""
    reconcile_folded_answers(DeferredQuestion)
    rows = DeferredQuestion.owner_pending().select_related("parked_task__ticket", "task_session__ticket")
    return withdraw_healed(rows)


def withhold(row: DeferredQuestion, problems: Sequence[str]) -> bool:
    """Move a pending owner *row* to the internal queue, auditing *problems*; ``True`` when this call moved it."""
    marker = row.dedupe_marker or f"withheld:{row.pk}"
    with transaction.atomic():
        moved = DeferredQuestion.objects.filter(
            pk=row.pk,
            evidence=row.evidence,
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
            answered_at__isnull=True,
            dismissed_at__isnull=True,
        ).update(audience=DeferredQuestion.Audience.INTERNAL, dedupe_marker=marker)
        if moved:
            DeferredQuestionAudit.objects.create(
                question=row, action=WITHHELD_ACTION, note="; ".join(problems), resolver_id=_WITHHELD_RESOLVER
            )
    if moved:
        row.audience, row.dedupe_marker = DeferredQuestion.Audience.INTERNAL, marker
    return bool(moved)


def record_withheld(
    question: str,
    problems: Sequence[str],
    *,
    parked_task: "Task | None",
    task_session: "Session | None",
    dedupe_marker: str,
) -> DeferredQuestion:
    """Record *question* as an internal row withheld for *problems* and parked on its task; once per marker."""
    with transaction.atomic():
        row = DeferredQuestion.record(
            question, parked_task=parked_task, task_session=task_session, dedupe_marker=dedupe_marker
        )
        if not DeferredQuestionAudit.objects.filter(question=row, action=WITHHELD_ACTION).exists():
            DeferredQuestionAudit.objects.create(
                question=row, action=WITHHELD_ACTION, note="; ".join(problems), resolver_id=_WITHHELD_RESOLVER
            )
    return row


@dataclass(slots=True)
class ProducerCardRepair:
    row: DeferredQuestion

    @staticmethod
    def _refuse(reason: str) -> NoReturn:
        raise DeferredQuestionError(reason)

    @contextmanager
    def unmirrored(self) -> Generator[DeferredQuestion]:
        slots = importlib.import_module("teatree.core.notify_question_drains")
        with slots.question_ping_slot(wait_for_sender=False) as held, transaction.atomic():
            if not held:
                self._refuse("the owner-card sender is busy; no facts were refreshed")
            current = DeferredQuestion.objects.select_for_update().get(pk=self.row.pk)
            self._require_unmirrored(current)
            yield current

    def _require_unmirrored(self, current: DeferredQuestion) -> None:
        if not current.is_pending or current.audience != current.Audience.ADMIN_QUESTION:
            self._refuse("only a pending owner card can refresh its checked facts")
        if current.slack_ts or current.slack_channel or current.thread_ts or current.applied_at or current.resolved_via:
            self._refuse("the owner card is already associated with a delivery")
        if (
            not current.dedupe_marker
            or DeferredQuestion.objects.filter(dedupe_marker=current.dedupe_marker).exclude(pk=current.pk).exists()
        ):
            self._refuse("the original producer's card marker is unknown or ambiguous")
        context = current.evidence.get("private_context", {})
        if not isinstance(context, dict):
            self._refuse("the original producer's card scope is unknown")
        overlay = current.parked_task.ticket.overlay if current.parked_task is not None else context.get("overlay", "")
        if not overlay:
            self._refuse("the original producer's card scope is unknown")
        ref = current.stable_notify_ref
        keys = (
            Q(idempotency_key=f"mirror-deferred-question:{ref}")
            | Q(idempotency_key=f"resurface-deferred-question:{ref}")
            | Q(idempotency_key__startswith=f"reask:{ref}:")
            | Q(idempotency_key=f"question-exhibit:{ref}")
        )
        if (
            TicketDmPost.objects.filter(question=current).exists()
            or BotPing.objects.filter(keys)
            .exclude(status__in=(BotPing.Status.NOOP, BotPing.Status.FAILED), posted_ts="")
            .exists()
        ):
            self._refuse("the owner card has delivery evidence or an unresolved delivery claim")

    @staticmethod
    def _stable(evidence: Mapping[str, object]) -> Mapping[str, object]:
        excluded = {"checked", "exhibit", *_COMPOSITION_FIELDS}
        return {key: value for key, value in evidence.items() if key not in excluded}

    def _require_same_decision(self, current: DeferredQuestion, proposed: DeferredQuestion) -> None:
        fields = (
            "question",
            "options_json",
            "options_hash",
            "parked_task_id",
            "task_session_id",
            "session_id",
            "tool_use_id",
            "generation",
            "run_id",
            "audience",
            "dedupe_marker",
            "slack_ts",
            "slack_channel",
            "thread_ts",
            "topic_key",
        )
        if any(getattr(current, field) != getattr(proposed, field) for field in fields) or self._stable(
            current.evidence
        ) != self._stable(proposed.evidence):
            self._refuse("the original producer's decision or private context changed; no facts were refreshed")

    @staticmethod
    def _snapshot(evidence: Mapping[str, object]) -> Mapping[str, object]:
        return {
            "checked": [redact_secrets(str(fact)) for fact in checked]
            if isinstance(checked := evidence.get("checked"), list)
            else [],
            "exhibit": redact_secrets(str(evidence.get("exhibit", ""))),
            "composition": {key: redact_secrets(str(evidence[key])) for key in _COMPOSITION_FIELDS if key in evidence},
            "sha256": hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest(),
        }

    @staticmethod
    def _problems(row: DeferredQuestion) -> list[str]:
        from teatree.core.owner_dm.admin_post_contract import text_problems

        card = QuestionCard.from_row(row.evidence, row.options_json)
        return [
            *(card.problems(row.question) if card is not None else ["the original card is missing"]),
            *map(str, text_problems(render_text(row))),
            *(["the card composer holds it for the factory to check"] if investigation_hold(row.evidence) else []),
        ]

    def refresh(self, proposed: DeferredQuestion) -> bool:
        if self.row.evidence == proposed.evidence or not self._problems(self.row):
            return False
        with self.unmirrored() as current:
            self._require_same_decision(current, proposed)
            before = current.evidence
            facts = {key: proposed.evidence.get(key, "") for key in ("checked", "exhibit")}
            if facts == {key: before.get(key, "") for key in facts}:
                return False
            if not self._problems(current):
                self._refuse("the stored owner card is already valid; no facts were refreshed")
            after = {key: value for key, value in {**before, **facts}.items() if key not in _COMPOSITION_FIELDS}
            current.evidence, current.composed_at = after, None
            if self._problems(current):
                self._refuse("the original producer's revised facts do not form a valid owner card")
            updated = DeferredQuestion.objects.filter(
                pk=current.pk, evidence=before, answered_at__isnull=True, dismissed_at__isnull=True, slack_ts=""
            ).update(evidence=after, composed_at=None)
            if not updated:
                self._refuse("the owner card changed while its facts were checked")
            current.audits.create(
                action="facts_refreshed",
                resolver_id="original_producer",
                note=json.dumps({"before": self._snapshot(before), "after": self._snapshot(after)}, sort_keys=True),
            )
            self.row.evidence, self.row.composed_at = after, None
            return True

    def withdraw(self, reason: str, *, resolver_id: str) -> None:
        with self.unmirrored() as current:
            if (
                current.evidence != self.row.evidence
                or current.question != self.row.question
                or current.options_json != self.row.options_json
            ):
                self._refuse("the original producer's card changed before withdrawal")
            current.mark_stale(reason, resolver_id=resolver_id)


def refresh_checked_facts(row: DeferredQuestion, proposed: DeferredQuestion) -> bool:
    return ProducerCardRepair(row).refresh(proposed)
