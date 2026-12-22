"""Deliver a recorded attempt's external effects after its settlement commits."""

import logging
from copy import deepcopy
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, NotRequired, TypedDict, cast

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from teatree.agents.conversation_result_poster import post_conversation_plan
from teatree.agents.plan_artifact_recorder import provision_planned_repositories
from teatree.agents.reactive_envelope_recorders import (
    announce_completed_architectural_review,
    deliver_answer,
    post_press_review_digest,
)
from teatree.agents.result_schema import AgentResultBlob
from teatree.agents.review_publication import ReviewPublication, publish_recorded_review
from teatree.core.modelkit.phases import ARCHITECTURAL_REVIEW_PHASE, normalize_phase
from teatree.core.models import PendingArticleSuggestion, Task, TaskAttempt

if TYPE_CHECKING:
    from django.db.models import QuerySet

logger = logging.getLogger(__name__)
_RETRY_AFTER = timedelta(minutes=15)
_BATCH_SIZE = 25


class _EffectPayload(TypedDict):
    phase: str
    provision: NotRequired[bool]
    answer: NotRequired[bool]
    digest: NotRequired[list[int]]
    digest_sources: NotRequired[int]
    review: NotRequired[ReviewPublication]
    announce: NotRequired[bool]
    conversation_plan: NotRequired[bool]


class ResultEffects:
    def __init__(self, task: Task, result: AgentResultBlob, phase: str) -> None:
        self._payload = _EffectPayload(phase=phase)
        normalized = normalize_phase(phase or task.phase)
        if normalized == ARCHITECTURAL_REVIEW_PHASE:
            self._payload["announce"] = True
        if normalized == "planning" and task.ticket.is_conversation() and result.get("plan_text"):
            self._payload["conversation_plan"] = True

    def provision(self) -> None:
        self._payload["provision"] = True

    def answer(self) -> None:
        self._payload["answer"] = True

    def digest(self, rows: list[PendingArticleSuggestion], sources_read: int) -> None:
        self._payload["digest"] = [row.pk for row in rows]
        self._payload["digest_sources"] = sources_read

    def review(self, publication: ReviewPublication) -> None:
        self._payload["review"] = publication

    @property
    def pending(self) -> _EffectPayload | None:
        return self._payload if len(self._payload) > 1 else None

    @staticmethod
    def after_commit(attempt: TaskAttempt) -> None:
        if attempt.pending_effects:
            transaction.on_commit(partial(_deliver, int(attempt.pk)), robust=True)


def _due(now: datetime) -> "QuerySet[TaskAttempt]":
    return TaskAttempt.objects.filter(
        Q(effects_retry_at__isnull=True) | Q(effects_retry_at__lte=now),
        pending_effects__isnull=False,
    )


def _dispatch(attempt: TaskAttempt, effects: _EffectPayload, result: AgentResultBlob) -> _EffectPayload | None:
    task = attempt.task
    phase = effects["phase"]
    if effects.get("provision"):
        provision_planned_repositories(task.ticket)
    if (ids := effects.get("digest")) is not None:
        post_press_review_digest(
            task,
            list(PendingArticleSuggestion.objects.filter(pk__in=ids).order_by("pk")),
            sources_read=effects.get("digest_sources", 0),
        )
    if effects.get("answer"):
        deliver_answer(task, result, phase=phase)
    if review := effects.get("review"):
        publish_recorded_review(task, result, review)
    if effects.get("announce"):
        announce_completed_architectural_review(task, result, phase=phase)
    if effects.get("conversation_plan") and not post_conversation_plan(task, result, phase=phase):
        return _EffectPayload(phase=phase, conversation_plan=True)
    return None


def _deliver(attempt_id: int) -> bool:
    now = timezone.now()
    deadline = now + _RETRY_AFTER
    if not _due(now).filter(pk=attempt_id).update(effects_retry_at=deadline):
        return False
    claimed = TaskAttempt.objects.filter(pk=attempt_id, effects_retry_at=deadline)
    attempt = claimed.select_related("task__ticket", "task__session").first()
    if attempt is None:
        return False
    before = cast("AgentResultBlob", attempt.result)
    result = deepcopy(before)
    pending = _dispatch(attempt, cast("_EffectPayload", attempt.pending_effects), result)
    with transaction.atomic():
        if (current := claimed.select_for_update().first()) is None:
            return False
        changed = {key: value for key, value in result.items() if before.get(key) != value}
        claimed.update(
            result={**current.result, **changed},
            pending_effects=pending,
            effects_retry_at=deadline if pending else None,
        )
    return pending is None


def recover_result_effects() -> int:
    delivered = 0
    for attempt_id in (
        _due(timezone.now()).order_by("effects_retry_at", "pk").values_list("pk", flat=True)[:_BATCH_SIZE]
    ):
        try:
            delivered += _deliver(attempt_id)
        except Exception:
            logger.exception("Could not deliver recorded effects of attempt %s", attempt_id)
    return delivered
