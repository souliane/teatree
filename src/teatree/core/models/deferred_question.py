"""Durable away-mode question backlog (BLUEPRINT §17.1 invariant 9 / §17.3 C3).

24/7 dual question-mode: when the resolved availability mode is ``away``,
the ``AskUserQuestion`` PreToolUse hook converts the tool call into a
:class:`DeferredQuestion` row instead of waiting on a TTY answer. The
question is *captured*, never silently dropped — exactly the §17.1
invariant 9 guarantee — and the user later answers it via
``t3 teatree questions list|answer|dismiss``.

Like ``OnBehalfApproval``, a guarded factory records the row, atomic
consumption resolves it once, and an audit row records the answer.

Unlike ``OnBehalfApproval`` (which records a *prior* approval the gate
*consumes*), a ``DeferredQuestion`` is a *queued question* the user
*resolves later*. The shape is identical — durable, single-use, scoped,
audited — so the team can reason about all four (DB, on-behalf, merge,
question) as the same primitive.
"""

from collections.abc import Callable, Collection, Mapping
from functools import partial
from typing import TYPE_CHECKING, ClassVar

from django.db import models, transaction
from django.db.models import F, Max, Q
from django.utils import timezone

from teatree.core.modelkit.answer_text import answered_with
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import question_actions
from teatree.core.models.operator_identity import PersonAttributedModel
from teatree.core.models.question_actions import (
    DeferredQuestionAuditQuerySet,
    DeferredQuestionQuerySet,
    action_marker_problem,
    held_question,
    open_planning_card_problem,
    reuse_held_question,
)
from teatree.core.models.question_repeat import with_prior_context
from teatree.core.models.question_settlement import settle_at_record
from teatree.core.models.question_text import options_digest
from teatree.core.models.question_withheld import carried_wait
from teatree.core.models.ticket_dm_thread import TicketDmPost
from teatree.core.telemetry.admission import record_lifecycle_transition

if TYPE_CHECKING:
    from datetime import datetime

    from teatree.core.models.session import Session
    from teatree.core.models.task import Task


#: The task a card is about when it parks none, named by its producer for the card's step line.
STEP_TASK_KEY = "step_task"


class DeferredQuestionError(ValueError):
    """A :class:`DeferredQuestion` was rejected at record time — contract failed."""


class DeferredQuestion(models.Model):
    """One queued user-directed question recorded while availability=away.

    The question text and options are the verbatim ``AskUserQuestion``
    payload; the hook layer (see ``question_mirror.handle_mirror_question_to_slack``)
    is the only producer. Single-use: once :meth:`consume` stamps either
    ``answered_at`` or ``dismissed_at``, the row no longer matches a
    pending-question scan. The original ``tool_use_id`` (when the harness
    emits one) is stored verbatim so audits can be cross-referenced to
    the transcript.
    """

    if TYPE_CHECKING:
        audits: models.Manager["DeferredQuestionAudit"]

    STATUS_PENDING = "pending"
    STATUS_ANSWERED = "answered"
    STATUS_DISMISSED = "dismissed"

    class ResolvedVia(models.TextChoices):
        UNRESOLVED = "", "Unresolved"
        SLACK = "slack", "Slack reply"
        LOCAL = "local", "Local CLI"
        STALE = "stale", "Stale"
        POLICY = "policy", "Policy auto-answer"  # Graduation: the dial answered, not a human
        AGENT = "agent", "Agent surface"
        OPERATOR = "operator", "Operator session"
        PERSON = "person", "Registered person who is not an admin"

    #: Provenance the server records and checks: the owner's Slack reply, graduated policy or own-session answer. A
    #: person who is not an admin answers as ``PERSON``, which no owner-channel gate reads as the owner's.
    OWNER_CHANNELS: ClassVar[frozenset[str]] = frozenset({ResolvedVia.SLACK, ResolvedVia.POLICY, ResolvedVia.OPERATOR})
    #: Where an admin answers in person: a Slack reply or the admin's own session; a policy answer is not one.
    ADMIN_ANSWER_CHANNELS: ClassVar[frozenset[str]] = frozenset({ResolvedVia.SLACK, ResolvedVia.OPERATOR})

    class Audience(models.TextChoices):
        ADMIN_QUESTION = "owner_question", "Owner question"
        INTERNAL = "internal", "Internal"

    question = models.TextField()
    # Derived at record time: ADMIN_QUESTION only for a named AdminDecision, else INTERNAL
    # (logged/statusline-only, never DM'd) — mirroring ``NotifyAudience``.
    audience = models.CharField(
        max_length=16,
        default=Audience.ADMIN_QUESTION,
        choices=Audience.choices,
        db_index=True,
    )
    evidence = models.JSONField(default=dict, blank=True)
    options_json = models.TextField(blank=True, default="")
    session_id = models.CharField(max_length=255, blank=True, default="")
    tool_use_id = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    answered_at = models.DateTimeField(null=True, blank=True)
    answer_text = models.TextField(blank=True, default="")
    dismissed_at = models.DateTimeField(null=True, blank=True)
    dismissed_reason = models.TextField(blank=True, default="")
    slack_ts = models.CharField(max_length=64, blank=True, default="")
    slack_channel = models.CharField(max_length=64, blank=True, default="")
    #: The admin-channel thread a card joins: its ticket, else its subject (``core.owner_dm.card_topics``).
    topic_key = models.CharField(max_length=80, blank=True, default="", db_index=True)
    thread_ts = models.CharField(max_length=64, blank=True, default="")
    options_hash = models.CharField(max_length=64, blank=True, default="")
    # Idempotency marker for escalation-once callers (repair-loop stalls, headless
    # needs-input parks): a non-empty marker collapses repeat records of the same
    # underlying signal to one PENDING row. Blank for the ordinary capture path.
    dedupe_marker = models.CharField(max_length=96, blank=True, default="", db_index=True)
    generation = models.PositiveIntegerField(default=0)
    run_id = models.CharField(max_length=255, blank=True, default="")
    parked_task = models.ForeignKey(
        "core.Task",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="deferred_questions",
    )
    task_session = models.ForeignKey(
        "core.Session",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    if TYPE_CHECKING:
        parked_task_id: int | None
        task_session_id: int | None
    resolved_via = models.CharField(
        max_length=8,
        blank=True,
        default="",
        choices=ResolvedVia.choices,
    )
    applied_at = models.DateTimeField(null=True, blank=True)
    # Age-backstop stamps. An escalation records that a row has sat past the
    # ceiling WITHOUT resolving it — the row stays pending. The ladder is bounded:
    # past question_drain.MAX_ESCALATIONS the sweep drains the row stale with an
    # audited reason, so "never silently dropped" holds as "never
    # dropped unaudited, and never before the owner was asked N times".
    escalated_at = models.DateTimeField(null=True, blank=True)
    escalation_count = models.PositiveIntegerField(default=0)
    # Set only by the card composer once a model wrote the text the owner reads; NULL means template text.
    composed_at = models.DateTimeField(null=True, blank=True)

    objects = DeferredQuestionQuerySet.as_manager()

    class Meta:
        db_table = "teatree_deferred_question"
        ordering: ClassVar = ["-created_at"]

    def __str__(self) -> str:
        return f"deferred-question<{self.pk}:{self.status} '{self.question[:40]}'>"

    @property
    def status(self) -> str:
        if self.answered_at is not None:
            return self.STATUS_ANSWERED
        if self.dismissed_at is not None:
            return self.STATUS_DISMISSED
        return self.STATUS_PENDING

    @property
    def is_pending(self) -> bool:
        return self.answered_at is None and self.dismissed_at is None

    @property
    def answered_on_owner_channel(self) -> bool:
        return self.answered_at is not None and self.resolved_via in self.OWNER_CHANNELS

    @property
    def answered_by_an_admin(self) -> bool:
        """Answered by an admin on an admin channel, not by a policy default."""
        return self.answered_on_owner_channel and self.resolved_via != self.ResolvedVia.POLICY

    def ask_again(self, *carried: str) -> "DeferredQuestion":
        """The same card once more under a marker of its own, keeping the *carried* evidence keys."""
        card = QuestionCard.from_row(self.evidence, self.options_json)
        again = type(self).record(self.question, dedupe_marker=f"{self.dedupe_marker}:{self.pk}", card=card)
        again.evidence |= {key: self.evidence[key] for key in carried if key in self.evidence}
        again.save(update_fields=["evidence"])
        return again

    @property
    def stable_notify_ref(self) -> str:
        """Stable discriminator for outward-notification idempotency keys.

        Prefers the harness-assigned ``tool_use_id`` — stable across restarts
        and independent of this DB's autoincrement — so a key built from it does
        not shift when the local pk does. Only when the harness supplied no
        ``tool_use_id`` does it fall back to the pk, qualified by the fleet
        ``instance_id`` (:mod:`teatree.instance_id`) so two instances'
        independently-numbered rows can never collide into a false-dedup on a
        shared operator DM surface. Never the bare local pk.
        """
        if self.tool_use_id:
            return self.tool_use_id
        from teatree.instance_id import instance_id

        return f"{instance_id()}:{self.pk}"

    @classmethod
    # ast-grep-ignore: ac-django-no-complexity-suppressions
    def record(  # noqa: PLR0913 — guarded factory: each kwarg is a documented column, kwargs-only.
        cls,
        question: str,
        *,
        options_json: str = "",
        session_id: str = "",
        tool_use_id: str = "",
        slack_ts: str = "",
        slack_channel: str = "",
        options_hash: str = "",
        generation: int = 0,
        run_id: str = "",
        dedupe_marker: str = "",
        parked_task: "Task | None" = None,
        task_session: "Session | None" = None,
        card: QuestionCard | None = None,
        evidence: Mapping[str, object] | None = None,
        private_context: Mapping[str, object] | None = None,
        composed: bool = False,
        refresh_unmirrored: Callable[["DeferredQuestion", "DeferredQuestion"], bool] | None = None,
        step_task: "Task | None" = None,
    ) -> "DeferredQuestion":
        """Record a guarded question; ``composed`` (the card composer only) marks model-written text as postable."""
        clean_question = question.strip()
        if not clean_question:
            msg = "question is required and must be non-empty"
            raise DeferredQuestionError(msg)
        if session_id.isdigit():
            msg = f"session_id {session_id!r} names a teatree Session; pass it as task_session"
            raise DeferredQuestionError(msg)
        from teatree.core.models.owner_card_recording import recorded_card, subject_refusal, with_card_overlay

        waiting = parked_task or task_session
        private_context = with_card_overlay(private_context, card, waiting=waiting, step_task=step_task)
        card = recorded_card(card, waiting.ticket if waiting else None, context=private_context) if card else None
        if card is not None and (problems := [*subject_refusal(card), *card.problems(clean_question)]):
            raise DeferredQuestionError("; ".join(problems))
        if problem := action_marker_problem(card, dedupe_marker):
            raise DeferredQuestionError(problem)
        if card is not None and card.options:
            options_json, options_hash = card.options_json(), options_hash or options_digest(card.option_dicts())
        if card is not None:
            card = with_prior_context(card, options_hash, clean_question)

        with transaction.atomic():
            marked = cls.objects.select_for_update().filter(dedupe_marker=dedupe_marker).order_by("-created_at", "-pk")
            parked_task, task_session = carried_wait(marked, parked_task, task_session)
            action = card is not None and card.action is not None
            subject = waiting.ticket if (waiting := parked_task or task_session) else None
            row = cls(
                question=clean_question,
                options_json=options_json or "",
                session_id=session_id or "",
                tool_use_id=tool_use_id or "",
                slack_ts=slack_ts or "",
                slack_channel=slack_channel or "",
                options_hash=options_hash or "",
                generation=generation,
                run_id=run_id or "",
                dedupe_marker=dedupe_marker or "",
                parked_task=parked_task,
                task_session=task_session,
                audience=cls.Audience.INTERNAL if card is None else cls.Audience.ADMIN_QUESTION,
                composed_at=timezone.now() if composed else None,
                evidence={
                    **(dict(evidence or {}) if card is None else card.to_evidence()),
                    **({"private_context": private_context} if private_context else {}),
                    **({STEP_TASK_KEY: step_task.pk} if step_task is not None else {}),
                },
            )
            if dedupe_marker and (
                held := held_question(marked, clean_question, owner=card is not None, action=action, subject=subject)
            ):
                return reuse_held_question(held, row, action=action, refresh_unmirrored=refresh_unmirrored)
            if card is not None and (
                problem := open_planning_card_problem(cls.objects, card.decision, dedupe_marker, parked_task)
            ):
                raise DeferredQuestionError(problem)
            row.save(force_insert=True)
            transaction.on_commit(
                partial(
                    record_lifecycle_transition,
                    kind="question.recorded",
                    entity_id=row.pk,
                    ticket_id=parked_task.ticket.pk if parked_task is not None else 0,
                )
            )
            if card is not None:
                settle_at_record(row, card)
            return row

    @classmethod
    def unmirrored_pending(cls) -> models.QuerySet["DeferredQuestion"]:
        """Owner questions ready for their first Slack mirror, oldest first."""
        return cls.owner_pending().filter(slack_ts="")

    @classmethod
    def supersedable(
        cls,
        *,
        session_id: str,
        run_id: str,
        audience: str = Audience.ADMIN_QUESTION,
    ) -> models.QuerySet["DeferredQuestion"]:
        """Pending rows a newer question of the same (session, run) may stale-mark, oldest first.

        Three exclusions, each one a way the owner silently loses a question. A
        DELIVERED row (``slack_ts != ""``) may already have the owner's Slack reply in
        flight, and dismissing it strands that reply on a row nothing can bind it to. An
        ``INTERNAL`` row is the box's own health queue, which ``task_repair`` records under
        a session id of its own. And an unnameable scope matches NOTHING rather than
        widening: a supersession that cannot say which run it belongs to would otherwise
        sweep every pending row in the session.
        """
        if not session_id or not run_id:
            return cls.objects.none()
        return cls.pending().filter(session_id=session_id, run_id=run_id, audience=audience, slack_ts="")

    def mark_mirrored(self, *, channel: str, slack_ts: str) -> bool:
        """Stamp the Slack mirror coordinates single-use; ``True`` on the transition.

        An idempotent ``UPDATE … WHERE slack_ts = ''`` so a concurrent second
        drain (or a re-tick after a partial stamp) sees 0 rows updated and does
        not re-stamp — the verify-by-re-read seam for the poster scanner.
        """
        if not channel or not slack_ts:
            return False
        updated = bool(
            type(self).objects.filter(pk=self.pk, slack_ts="").update(slack_ts=slack_ts, slack_channel=channel)
        )
        if updated:
            self.slack_ts = slack_ts
            self.slack_channel = channel
            transaction.on_commit(partial(record_lifecycle_transition, kind="question.mirrored", entity_id=self.pk))
        return updated

    @classmethod
    def next_generation(cls, *, session_id: str, run_id: str) -> int:
        """The next per-(session, run) question cursor — ``max(generation) + 1``.

        A Slack reply resolves only the current generation, so each new
        captured question for a (session, run) scope claims a strictly
        higher cursor. Atomic max-then-increment under the row lock the
        caller already holds when superseding the prior generation.
        """
        current = cls.objects.filter(session_id=session_id, run_id=run_id).aggregate(top=Max("generation"))["top"]
        return (current or 0) + 1

    @classmethod
    def _reply_candidates(cls, *, channel: str, after_ts: str) -> models.QuerySet["DeferredQuestion"]:
        """Pending rows mirrored to *channel* whose mirror ts precedes *after_ts*.

        The ``after_ts`` guard is the one invariant every reply-binding query
        shares: a reply can never answer a question posted after it.
        """
        return cls.objects.filter(
            slack_channel=channel,
            slack_ts__lt=after_ts,
            slack_ts__gt="",
            answered_at__isnull=True,
            dismissed_at__isnull=True,
        )

    @classmethod
    def live_for_reply(cls, *, channel: str, after_ts: str) -> "DeferredQuestion | None":
        """The most recently captured pending question mirrored to *channel* before *after_ts*.

        Recency is a heuristic, not identity: with a deep mirrored backlog the
        newest row is reliably NOT the one an unaddressed reply answers. Reply
        binding therefore goes through :meth:`posted_since` /
        :meth:`sole_for_reply`; this stays the cursor for the capture path.

        Recency, not ``generation``, orders the candidates: the cursor
        :meth:`next_generation` mints is scoped to one ``(session_id, run_id)``,
        so comparing it across the many scopes that mirror into one DM binds a
        reply to whichever scope happens to count highest. Within a scope the
        two agree — a superseded question is already stale — so nothing is lost.
        """
        if not channel or not after_ts:
            return None
        return cls._reply_candidates(channel=channel, after_ts=after_ts).order_by("-created_at", "-pk").first()

    @classmethod
    def posted_since(cls, *, channel: str, root_ts: str, before_ts: str) -> models.QuerySet["DeferredQuestion"]:
        """Cards posted within a thread's time span, including cards now closed."""
        if not channel or not root_ts or not before_ts:
            return cls.objects.none()
        return cls.objects.filter(
            slack_channel=channel, slack_ts__gte=root_ts, slack_ts__lt=before_ts, slack_ts__gt=""
        ).order_by("slack_ts", "pk")

    @classmethod
    def sole_for_reply(cls, *, channel: str, after_ts: str) -> "DeferredQuestion | None":
        """The only live question on *channel*, or ``None`` when there is not exactly one.

        The fallback for a top-level reply that names no question: with a single
        pending mirror the reply cannot be for anything else, and with two or
        more it is unattributable — so nothing binds rather than the wrong row.
        """
        if not channel or not after_ts:
            return None
        nested_question_ids = (
            TicketDmPost.objects.filter(channel=channel, question_id__isnull=False)
            .exclude(slack_ts=F("thread__root_ts"))
            .values_list("question_id", flat=True)
        )
        candidates = list(
            cls._reply_candidates(channel=channel, after_ts=after_ts)
            .exclude(pk__in=nested_question_ids)
            .exclude(Q(thread_ts__gt="") & ~Q(thread_ts=F("slack_ts")))[:2]
        )
        return candidates[0] if len(candidates) == 1 else None

    def mark_stale(self, reason: str, *, resolver_id: str = "") -> bool:
        """Dismiss this pending row as stale with an audit row; see :func:`question_actions.mark_stale`."""
        return question_actions.mark_stale(self, reason, resolver_id=resolver_id)

    def mark_escalated(self, note: str) -> bool:
        """Age-stamp this pending row without resolving it; see :func:`question_actions.mark_escalated`."""
        return question_actions.mark_escalated(self, note)

    def apply_answer(self, answer: str, *, resolved_via: str) -> "DeferredQuestion | None":
        """Resolve this pending row with *answer*, stamping ``resolved_via``.

        Wraps :meth:`consume` (the single-use CAS that stamps
        ``answered_at`` + ``answer_text``) and additionally records
        ``resolved_via``. Returns the consumed row, or ``None`` when the
        row was already resolved (a concurrent answer won).
        """
        with transaction.atomic():
            row = type(self).consume(self.pk, answer=answer)
            if row is None:
                return None
            row.resolved_via = resolved_via
            row.save(update_fields=["resolved_via"])
            return row

    def apply_delegated(
        self, answer: str, *, actor: str, rule: str, evidence: Mapping[str, object], action: str = "answered"
    ) -> "DeferredQuestion | None":
        """Answer for the owner on the agent surface, audited as ``agent:<actor>``; action cards and limits refuse.

        Never an owner channel, so no owner-answer read counts it; ``resume_on_answer`` still resumes the waiting
        task. ``None`` when the row was already settled.
        """
        if reason := question_actions.delegated_refusal(self):
            raise DeferredQuestionError(reason)
        with transaction.atomic():
            row = self.apply_answer(answer, resolved_via=self.ResolvedVia.AGENT)
            if row is None:
                return None
            stamp = {"actor": actor, "rule": rule, "evidence": dict(evidence), "applied_at": timezone.now().isoformat()}
            row.evidence = {**(row.evidence if isinstance(row.evidence, dict) else {}), "delegated": stamp}
            row.save(update_fields=["evidence"])
            DeferredQuestionAudit.objects.delegated(row, answer, stamp, action=action)
            return row

    @classmethod
    def pending(cls, *, using: str | None = None) -> models.QuerySet["DeferredQuestion"]:
        """Return the unanswered, undismissed queue, oldest first.

        The statusline and ``t3 teatree questions list`` use this — a row whose
        ``answered_at`` or ``dismissed_at`` is set is excluded.
        """
        manager = cls.objects.using(using) if using else cls.objects
        return manager.filter(answered_at__isnull=True, dismissed_at__isnull=True).order_by("created_at")

    @classmethod
    def owner_pending(cls) -> models.QuerySet["DeferredQuestion"]:
        return cls.pending().filter(audience=cls.Audience.ADMIN_QUESTION)

    @classmethod
    def internal_pending(cls) -> models.QuerySet["DeferredQuestion"]:
        return cls.pending().filter(audience=cls.Audience.INTERNAL)

    @classmethod
    def answered_by_admin(cls, chosen: Collection[str]) -> models.QuerySet["DeferredQuestion"]:
        """Rows an admin answered in person (Slack or their own session) with one of *chosen*: a decision's reply."""
        return cls.objects.filter(
            answered_with(chosen), answered_at__isnull=False, resolved_via__in=cls.ADMIN_ANSWER_CHANNELS
        )

    @classmethod
    def answered_in_slack_between(cls, since: "datetime", until: "datetime") -> models.QuerySet["DeferredQuestion"]:
        return cls.objects.filter(answered_at__range=(since, until), resolved_via=cls.ResolvedVia.SLACK)

    @classmethod
    def consume(
        cls,
        question_id: int,
        *,
        answer: str = "",
        dismissed_reason: str = "",
        using: str | None = None,
    ) -> "DeferredQuestion | None":
        """Atomically resolve a pending question.

        Exactly one of ``answer`` / ``dismissed_reason`` must be non-empty
        — the caller chooses answer vs dismiss. Returns the consumed row
        (so the caller can write the audit) or ``None`` when the
        question is missing or already resolved. ``select_for_update``
        + ``answered_at``/``dismissed_at`` stamps make resolution
        single-use even under a concurrent second answer.
        """
        if bool(answer.strip()) == bool(dismissed_reason.strip()):
            msg = "consume requires exactly one of answer / dismissed_reason"
            raise DeferredQuestionError(msg)

        manager = cls.objects.using(using) if using else cls.objects
        with transaction.atomic(using=using):
            row = (
                manager.select_for_update()
                .filter(pk=question_id, answered_at__isnull=True, dismissed_at__isnull=True)
                .first()
            )
            if row is None:
                return None
            now = timezone.now()
            if answer.strip():
                row.answered_at = now
                row.answer_text = answer
                row.save(update_fields=["answered_at", "answer_text"], using=using)
                kind = "question.answered"
            else:
                row.dismissed_at = now
                row.dismissed_reason = dismissed_reason
                row.save(update_fields=["dismissed_at", "dismissed_reason"], using=using)
                kind = "question.dismissed"
            transaction.on_commit(partial(record_lifecycle_transition, kind=kind, entity_id=row.pk), using=using)
            return row


class DeferredQuestionAudit(PersonAttributedModel):
    """Post-resolution audit of a :class:`DeferredQuestion`.

    Mirrors ``OnBehalfAudit`` / ``DbAudit`` / ``MergeAudit``: who resolved,
    what they answered (or why they dismissed), when. One row per
    resolution; the gate writes it inside the same atomic block as
    :meth:`DeferredQuestion.consume` so the resolution and the audit
    land together or not at all.
    """

    question = models.ForeignKey(
        DeferredQuestion,
        on_delete=models.CASCADE,
        related_name="audits",
    )
    action = models.CharField(max_length=16)
    answer_text = models.TextField(blank=True, default="")
    dismissed_reason = models.TextField(blank=True, default="")
    # Why a NON-resolving action fired. Separate from ``dismissed_reason`` because an
    # escalation leaves the row pending — reusing the dismissal column would read as
    # a resolution that never happened.
    note = models.TextField(blank=True, default="")
    resolver_id = models.CharField(max_length=255, blank=True, default="")
    resolved_at = models.DateTimeField(default=timezone.now)

    objects = DeferredQuestionAuditQuerySet.as_manager()

    class Meta:
        db_table = "teatree_deferred_question_audit"
        ordering: ClassVar = ["-resolved_at"]

    def __str__(self) -> str:
        return f"deferred-question-audit<{self.action}:{self.question.pk} by {self.resolver_id or '?'}>"
