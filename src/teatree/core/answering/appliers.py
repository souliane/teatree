"""Each answered card reaches the code that acts on it, exactly once, whichever path recorded the answer.

An overlay offers ``runtime.answer_appliers()``: a mapping from a ``dedupe_marker`` prefix to a
callable that acts on one answered row and returns ``True`` only when it acted. :func:`apply_answered`
drains answered, unapplied rows under a registered prefix and claims ``applied_at`` only after its
applier acted, so a crash or a raising applier leaves the row to be replayed by the next pass.
An applier runs inside the transaction that locks its row, unless it is an :class:`OutsideWriteWindow`; a
:class:`ReadsGitFirst` applier has the git it reads there read before that transaction opens.
A :class:`ReadElsewhere` entry names the reader that takes its kind's answer when the work it gates runs; no pass
drains it. An answer no reader takes is reported once, when it is given (:func:`answer_has_no_reader`).
"""

import logging
from collections.abc import Callable, Collection, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from functools import partial, reduce
from operator import or_
from typing import Final, cast

from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from teatree.core.modelkit.gate_registry import ANSWER_READERS, OVERRIDE_LIFT_APPLIER, get_resolver
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.pending_article_suggestion import PendingArticleSuggestion
from teatree.core.models.question_actions import is_action_question
from teatree.core.models.task_handoff import APPROVED_STEP_PHASE, apply_deferred_approved_step
from teatree.types import OVERRIDE_LIFT_CARD, START_TICKET_CARD, TICKET_NOT_WANTED_CARD
from teatree.utils.git_replay import read_ahead
from teatree.utils.overlay_reader import all_overlays

type AnswerApplier = Callable[[DeferredQuestion], bool]

APPLY_FAILED_AUDIT_ACTION: Final = "apply_failed"
NO_READER_AUDIT_ACTION: Final = "no_reader"
NOT_APPLIED_AUDIT_ACTION: Final = "not_applied"
NOT_APPLIED_NOTE: Final = "answered by a non-admin, not applied"
_RESOLVER: Final = "apply_answered"
_NOTE_CHARS: Final = 500
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class OutsideWriteWindow:
    """An applier that reads the forge or a model: it runs with no write transaction open, refusing its own repeats."""

    applier: AnswerApplier

    def __call__(self, row: DeferredQuestion) -> bool:
        return self.applier(row)


@dataclass(frozen=True, slots=True)
class ReadsGitFirst:
    """An applier that reads git inside its row's transaction: *reads* reads that git first, answered from memory."""

    applier: AnswerApplier
    reads: Callable[[DeferredQuestion], object]

    def __call__(self, row: DeferredQuestion) -> bool:
        return self.applier(row)


@dataclass(frozen=True, slots=True)
class ReadElsewhere:
    """A card kind whose answer *reader* takes when the work the card gates runs again."""

    reader: Callable[..., object]


type AnswerReader = AnswerApplier | ReadElsewhere


def registered_readers() -> dict[str, AnswerReader]:
    """Core's own card kinds, then each overlay's entries by marker prefix; the first keeps a prefix."""
    from django.core.exceptions import ImproperlyConfigured

    readers: dict[str, AnswerReader] = {
        PendingArticleSuggestion.CARD_PREFIX: PendingArticleSuggestion.apply_card_answer,
        START_TICKET_CARD: OutsideWriteWindow(cast("AnswerApplier", get_resolver("start_card_applier"))),
        TICKET_NOT_WANTED_CARD: cast("AnswerApplier", get_resolver("not_wanted_card_applier")),
        OVERRIDE_LIFT_CARD: cast("AnswerApplier", get_resolver(OVERRIDE_LIFT_APPLIER)),
        **cast("Callable[[], Mapping[str, AnswerReader]]", get_resolver(ANSWER_READERS))(),
    }
    try:
        overlays = list(all_overlays().values())
    except ImproperlyConfigured:
        return readers
    for overlay in overlays:
        hook: Callable[[], Mapping[str, AnswerReader]] | None = overlay.answer_appliers
        for prefix, reader in (hook() if hook is not None else {}).items():
            if prefix:
                readers.setdefault(prefix, reader)
    return readers


def registered_appliers() -> dict[str, AnswerApplier]:
    return {prefix: reader for prefix, reader in registered_readers().items() if not isinstance(reader, ReadElsewhere)}


def waits_for_an_admin(row: DeferredQuestion) -> bool:
    """Whether a registered applier owns *row*: each acts only on an admin's own answer, never on an agent's."""
    return any(row.dedupe_marker.startswith(prefix) for prefix in registered_appliers())


def answer_has_no_reader(row: DeferredQuestion) -> bool:
    """Whether no code takes *row*'s answer: no task waits on it, no gate rereads it, no registered entry owns it."""
    if row.audience != row.Audience.ADMIN_QUESTION or row.answered_at is None or row.applied_at is not None:
        return False
    if row.dismissed_at is not None:
        return False
    if not row.dedupe_marker or row.parked_task_id or row.task_session_id or is_action_question(row):
        return False
    return not any(row.dedupe_marker.startswith(prefix) for prefix in registered_readers())


def apply_answered(*, question_ids: Collection[int] | None = None) -> int:
    """Apply every answered, unapplied row a registered applier owns; the count applied. Never raises.

    An answer to a row of *question_ids* that no code took is reported once: an admin's with no reader, a person's
    an applier left unapplied, whose card goes back to pending for an admin.
    """
    try:
        appliers = registered_appliers()
    except Exception:
        logger.exception("The answer appliers could not be read; answered cards wait for the next pass")
        return 0
    owned = reduce(
        or_,
        (Q(dedupe_marker__startswith=prefix) for prefix in appliers),
        Q(evidence__has_key=APPROVED_STEP_PHASE),
    )
    rows = DeferredQuestion.objects.filter(owned, answered_at__isnull=False, applied_at__isnull=True)
    if question_ids is not None:
        rows = rows.filter(pk__in=question_ids)
    applied = 0
    failed: set[int] = set()
    for pk in list(rows.order_by("answered_at", "pk").values_list("pk", flat=True)):
        try:
            applied += _apply_one(pk, appliers)
        except Exception as exc:
            logger.exception("The answer to question %s was not applied; the next pass replays it", pk)
            _note_failure(pk, exc)
            failed.add(pk)
    if question_ids is not None:
        _report_untaken(set(question_ids) - failed)
    return applied


def _apply_one(pk: int, appliers: Mapping[str, AnswerApplier]) -> bool:
    unapplied = DeferredQuestion.objects.filter(pk=pk, applied_at__isnull=True)
    if (row := unapplied.first()) is None:
        return False
    applier = _applier_for(row, appliers)
    if isinstance(applier, OutsideWriteWindow):
        return _apply_and_stamp(applier, row, unapplied)
    read_first = read_ahead(partial(applier.reads, row)) if isinstance(applier, ReadsGitFirst) else nullcontext()
    with read_first, transaction.atomic():
        if (row := unapplied.select_for_update().first()) is None:
            return False
        return _apply_and_stamp(applier, row, unapplied)


def _apply_and_stamp(applier: AnswerApplier, row: DeferredQuestion, unapplied: QuerySet[DeferredQuestion]) -> bool:
    if acted := applier(row):
        # An applier may stamp applied_at itself; either way the row is applied once.
        unapplied.update(applied_at=timezone.now())
    return acted


def _applier_for(row: DeferredQuestion, appliers: Mapping[str, AnswerApplier]) -> AnswerApplier:
    prefix = max((key for key in appliers if row.dedupe_marker.startswith(key)), key=len, default=None)
    return appliers[prefix] if prefix is not None else apply_deferred_approved_step


def _report_untaken(question_ids: Collection[int]) -> None:
    try:
        for row in DeferredQuestion.objects.filter(pk__in=question_ids):
            reported = set(row.audits.values_list("action", flat=True))
            if row.answered_by_an_admin and answer_has_no_reader(row) and NO_READER_AUDIT_ACTION not in reported:
                logger.error("Question %s was answered, but no code takes its answer (%s)", row.pk, row.dedupe_marker)
                note = f"no registered entry reads {row.dedupe_marker!r}"
                DeferredQuestionAudit.objects.create(
                    question_id=row.pk, action=NO_READER_AUDIT_ACTION, note=note, resolver_id=_RESOLVER
                )
            elif row.resolved_via == row.ResolvedVia.PERSON and row.applied_at is None and waits_for_an_admin(row):
                with transaction.atomic():
                    if NOT_APPLIED_AUDIT_ACTION not in reported:
                        DeferredQuestionAudit.objects.create(
                            question_id=row.pk,
                            action=NOT_APPLIED_AUDIT_ACTION,
                            note=NOT_APPLIED_NOTE,
                            resolver_id=_RESOLVER,
                        )
                    DeferredQuestion.objects.reopen_unapplied(row.pk)
    except Exception:
        logger.exception("The answers to questions %s could not be checked for a reader", sorted(question_ids))


def _note_failure(pk: int, exc: Exception) -> None:
    note = f"{type(exc).__name__}: {exc}"[:_NOTE_CHARS]
    try:
        audits = DeferredQuestionAudit.objects.filter(question_id=pk, action=APPLY_FAILED_AUDIT_ACTION)
        if audits.order_by("-resolved_at", "-pk").values_list("note", flat=True).first() != note:
            DeferredQuestionAudit.objects.create(
                question_id=pk, action=APPLY_FAILED_AUDIT_ACTION, note=note, resolver_id=_RESOLVER
            )
    except Exception:
        logger.exception("The failed apply of question %s could not be noted", pk)


__all__ = [
    "APPLY_FAILED_AUDIT_ACTION",
    "NOT_APPLIED_AUDIT_ACTION",
    "NO_READER_AUDIT_ACTION",
    "AnswerApplier",
    "AnswerReader",
    "OutsideWriteWindow",
    "ReadElsewhere",
    "answer_has_no_reader",
    "apply_answered",
    "registered_appliers",
    "registered_readers",
    "waits_for_an_admin",
]
