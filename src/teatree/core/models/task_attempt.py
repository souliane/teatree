from datetime import datetime
from functools import partial, reduce
from operator import or_
from typing import TYPE_CHECKING, ClassVar, Protocol, cast

from django.db import models, router, transaction
from django.db.models.functions import Coalesce
from django.utils import timezone

from teatree.core.modelkit.gate_registry import get
from teatree.core.modelkit.task_failure_taxonomy import (
    CANDIDATE_FAULT_KINDS,
    VENUE_LIMIT_PREFIX,
    FailureKind,
    classify_failure,
)
from teatree.core.models.repeat_failure import failure_recording_time, record_repeat_failure
from teatree.core.models.task import Task
from teatree.core.models.task_attempt_park import coalesce_repeated_park, record_admission_hold
from teatree.core.models.task_attempt_settlement import historical_late_interruption
from teatree.core.models.task_attempt_start import stamp_attempt_start, work_started_at
from teatree.core.models.task_repair_queries import next_repair_iteration
from teatree.core.models.usage_window_state import ADMISSION_HELD_PREFIX, LIMIT_PARKED_PREFIX, PARK_ERROR_PREFIXES
from teatree.core.repair_loop import terminal_reason_fingerprint
from teatree.core.telemetry.admission import LifecycleEvent, record_lifecycle_event
from teatree.llm.anthropic_limits import LOGIN_NOT_ALLOWED_MARKER, LimitCause, window_horizon
from teatree.utils.session_ref import session_ref

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from teatree.core.cost import AttemptUsage, CostBreakdown, UsageGroup


#: The key of an attempt's result that says its session closed at the rollover bound, so no one resumes it.
ROLLED_OVER_KEY = "rolled_over"


def fits_its_window(context_tokens: int | None, window_tokens: int | None) -> bool:
    """Whether a conversation of *context_tokens* can go on in a model whose window is *window_tokens*.

    The served model's own window is the only bound on a conversation's size: teatree sets none of its own, and
    the room a turn needs is made by the harness's compaction. An unknown size or window says nothing against it.
    """
    return context_tokens is None or window_tokens is None or context_tokens < window_tokens


#: The columns an attempt's billed spend lives in — the cost ledger no park bookkeeping may fold or prune away.
BILLED_COLUMNS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "cost_usd")

PARK_ERROR_Q = reduce(or_, (models.Q(error__startswith=prefix) for prefix in PARK_ERROR_PREFIXES))


class _Repeats[T](Protocol):
    def __add__(self, value: int, /) -> T: ...


def _including_first_observation[T](repeats: _Repeats[T]) -> T:
    return repeats + 1


class TaskAttemptQuerySet(models.QuerySet):
    def latest_of_tasks(self, task_ids: "Collection[int]") -> "TaskAttemptQuerySet":
        latest = self.filter(task_id__in=task_ids).values("task_id").annotate(latest=models.Max("pk")).values("latest")
        return self.filter(pk__in=latest)

    def with_previous_end(self) -> "TaskAttemptQuerySet":
        """Annotate ``previous_end``, when the task's previous finished attempt ended."""
        previous = (
            self.model.objects.effective()
            .filter(task=models.OuterRef("task"), pk__lt=models.OuterRef("pk"), ended_at__isnull=False)
            .order_by("-pk")
            .values("ended_at")[:1]
        )
        return self.annotate(previous_end=models.Subquery(previous))

    def skill_loads_in_session(self, session_id: str) -> list[str]:
        if not session_id:
            return []
        prior_loads = self.filter(agent_session_id=session_id).values_list(
            "result__skill_assurance__observed_loads", flat=True
        )
        return [name for loads in prior_loads if isinstance(loads, list) for name in loads if isinstance(name, str)]

    def record_kept_work(self, task_id: int, ref: str, *, pushed_sha: str) -> int:
        """Stamp the landed *ref* on the attempt that kept it, or on the task's newest one when it ended unrecorded."""
        if kept := self.filter(task_id=task_id, kept_ref__contains=ref).update(pushed_sha=pushed_sha):
            return kept
        newest = self.filter(task_id=task_id, kept_ref="").order_by("-pk").values("pk")[:1]
        return self.filter(pk__in=newest).update(kept_ref=ref, pushed_sha=pushed_sha)

    def effective(self) -> "TaskAttemptQuerySet":
        return self.filter(late_interruption=False).exclude(historical_late_interruption())

    def park_observations(self) -> int:
        return self.effective().aggregate(
            total=models.Sum(_including_first_observation(models.F("park_repeats")), default=0)
        )["total"]

    def parks(self) -> "TaskAttemptQuerySet":
        return self.effective().filter(PARK_ERROR_Q)

    def admission_holds(self, since: datetime, until: datetime) -> "TaskAttemptQuerySet":
        return self.filter(
            error__startswith=ADMISSION_HELD_PREFIX,
            started_at__lte=until,
            ended_at__gte=since,
        ).order_by("-ended_at", "-pk")

    def excluding_parks(self) -> "TaskAttemptQuerySet":
        return self.exclude(PARK_ERROR_Q)

    def real_dispatches(self) -> "TaskAttemptQuerySet":
        return (
            self.excluding_parks()
            .filter(output_tokens__isnull=False, usage_unknown=False)
            .select_related("task", "task__parent_task")
        )

    def context_trail(self) -> dict[int, list[tuple[int, int | None]]]:
        """Each task's non-park attempts as ``(attempt id, context_tokens)``, oldest first."""
        trail: dict[int, list[tuple[int, int | None]]] = {}
        for task_id, attempt_id, context in (
            self.excluding_parks().order_by("task_id", "pk").values_list("task_id", "pk", "context_tokens")
        ):
            trail.setdefault(task_id, []).append((attempt_id, context))
        return trail

    def _since_last_park(self) -> "TaskAttemptQuerySet":
        effective = self.effective()
        last_park = (
            effective.filter(error__startswith=LIMIT_PARKED_PREFIX).order_by("-pk").values_list("pk", flat=True).first()
        )
        return effective.filter(pk__gt=last_park or 0)

    def failed_route_candidates(self, source_skill: str) -> dict[int, int]:
        """Route candidate index -> its latest failed attempt's id, since the task's last usage-window park."""
        failed = self._since_last_park().filter(
            route_source_skill=source_skill,
            route_candidate_index__isnull=False,
            outcome__in=TaskAttempt.FAILED_OUTCOMES,
            failure_kind__in=CANDIDATE_FAULT_KINDS,
        )
        return dict(failed.order_by("pk").values_list("route_candidate_index", "pk"))

    def venue_limited_candidates(self, source_skill: str) -> dict[int, str]:
        """Route candidate index -> the venue limit it answered, since the task's last park."""
        limited = self._since_last_park().filter(
            route_source_skill=source_skill,
            route_candidate_index__isnull=False,
            error__startswith=VENUE_LIMIT_PREFIX,
        )
        return dict(limited.order_by("pk").values_list("route_candidate_index", "error"))

    def refused_logins(self) -> frozenset[str]:
        """The logins whose own account setting refused one of these runs within the re-probe horizon."""
        refused = (
            self.effective()
            .filter(
                models.Q(error__startswith=LOGIN_NOT_ALLOWED_MARKER)
                | models.Q(error__startswith=f"{LIMIT_PARKED_PREFIX}{LOGIN_NOT_ALLOWED_MARKER}"),
            )
            .exclude(account="")
        )
        if (horizon := window_horizon(LimitCause.LOGIN_NOT_ALLOWED)) is not None:
            refused = refused.filter(ended_at__gte=timezone.now() - horizon)
        return frozenset(refused.values_list("account", flat=True))

    def create(self, **kwargs: object) -> "TaskAttempt":
        """Fold consecutive polls of the same usage-window park into the latest attempt.

        Each repeat increments ``park_repeats`` and retains the latest observed end. A new park reason,
        an intervening attempt, billed or unknown usage, or a recorded lane starts a new row.
        """
        if (
            any(kwargs.get(column) is not None for column in BILLED_COLUMNS)
            or kwargs.get("usage_unknown")
            or kwargs.get("lane")
            or kwargs.get("late_interruption")
        ):
            return super().create(**kwargs)
        coalesced = coalesce_repeated_park(
            self.model,
            task=kwargs.get("task"),
            error=kwargs.get("error"),
            ended_at=kwargs.get("ended_at"),
        )
        return coalesced if coalesced is not None else super().create(**kwargs)

    def record_admission_hold(
        self, task_pk: int, reason: str, *, release_seat: bool = False, own_park: bool = False
    ) -> None:
        record_admission_hold(self.model, task_pk, reason, release_seat=release_seat, own_park=own_park)

    def prunable_parks(self, cutoff: datetime) -> "TaskAttemptQuerySet":
        """Park-audit rows safe to delete, whatever their task's state.

        ``usage_window.record_park`` returns the task to the queue PENDING, so while
        that task stays active no task-history lane can reach its parks. Once it
        finishes and its ticket goes quiet, the task lanes delete any park this lane
        has not already taken, with the task.

        This lane asks the park's own three questions instead.

        **Is it a park?** ``error`` carries a :data:`PARK_ERROR_PREFIXES` marker —
        written by ``record_park`` or the checkout fence's park, and already the
        definition the coalescer, the iteration stamp and the park-spin detector
        share. An exact prefix, not a shape heuristic: a ``stuck_loop:``
        lease-loss breach is a genuine watchdog failure record, and is deliberately
        NOT swept in with it.

        **Does it carry billed telemetry?** Never delete a row holding a token or
        cost figure. A park records none by construction, so this can only fire on a
        future writer or a marker collision — which is the point: the priced rows are
        the entire cost ledger, and no marker-string change may put them in reach.

        **Is it stale?** Measured on ``ended_at``, the LAST time the park was
        observed — not ``started_at``. A repeated park folds into ONE row whose
        ``started_at`` stays ancient while ``ended_at`` refreshes each poll, so a
        ``started_at`` window would delete exactly the live "still parked, N polls
        later" row. ``started_at`` is the fallback when ``ended_at`` was never set.
        """
        return (
            self.parks()
            .filter(
                **{f"{column}__isnull": True for column in BILLED_COLUMNS},
            )
            .filter(
                models.Q(ended_at__lt=cutoff) | models.Q(ended_at__isnull=True, started_at__lt=cutoff),
            )
        )

    def usages(self) -> "list[AttemptUsage]":
        """Map each attempt to the :class:`AttemptUsage` the cost layer reads."""
        AttemptUsage = cast("type[AttemptUsage]", get("cost", "AttemptUsage"))  # noqa: N806 — PascalCase binds a runtime-resolved model class, matching its class name

        return [
            AttemptUsage(
                model=row.model or None,
                reported_cost_usd=row.cost_usd,
                input_tokens=row.input_tokens or 0,
                output_tokens=row.output_tokens or 0,
                cache_read_tokens=row.cache_read_tokens or 0,
                cache_write_tokens=row.cache_write_tokens or 0,
                lane=row.lane,
                estimated=row.cost_is_estimated,
                phase=row.task.phase,
            )
            for row in self.select_related("task").only(
                "model",
                "cost_usd",
                "input_tokens",
                "output_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "lane",
                "cost_is_estimated",
                "task__phase",
            )
        ]

    def usage_groups(self) -> "list[UsageGroup]":
        """Token totals per costing key, aggregated by the database.

        One row per distinct ``(model, lane, phase, estimated, reported?)`` — a
        handful of rows however many attempts the queryset spans. ``reported?``
        must be part of the key: a group mixing attempts that reported a cost with
        attempts that did not cannot be priced as one bucket.
        """
        UsageGroup = cast("type[UsageGroup]", get("cost", "UsageGroup"))  # noqa: N806 — PascalCase binds a runtime-resolved model class, matching its class name

        rows = (
            self.annotate(cost_reported=models.Q(cost_usd__isnull=False))
            .values("model", "lane", "task__phase", "cost_is_estimated", "cost_reported")
            .annotate(
                reported_total=models.Sum("cost_usd"),
                input_total=Coalesce(models.Sum("input_tokens"), 0),
                output_total=Coalesce(models.Sum("output_tokens"), 0),
                cache_read_total=Coalesce(models.Sum("cache_read_tokens"), 0),
                cache_write_total=Coalesce(models.Sum("cache_write_tokens"), 0),
                attempt_count=models.Count("pk"),
            )
            .order_by()
        )
        return [
            UsageGroup(
                model=row["model"] or None,
                lane=row["lane"],
                phase=row["task__phase"],
                estimated=row["cost_is_estimated"],
                reported_cost_usd=row["reported_total"] if row["cost_reported"] else None,
                input_tokens=row["input_total"],
                output_tokens=row["output_total"],
                cache_read_tokens=row["cache_read_total"],
                cache_write_tokens=row["cache_write_total"],
                attempts=row["attempt_count"],
            )
            for row in rows
        ]

    def cost_breakdown(self) -> "CostBreakdown":
        """SDK-equivalent spend across the attempts in this queryset.

        Aggregated by the database (:meth:`usage_groups`), never by instantiating
        each attempt: the cycle-to-date chip spans the whole table, and walking
        every row through the ORM makes the health page slow.
        """
        CostBreakdown = cast("type[CostBreakdown]", get("cost", "CostBreakdown"))  # noqa: N806 — PascalCase binds a runtime-resolved model class, matching its class name

        return CostBreakdown.from_groups(self.usage_groups())


class TaskAttempt(models.Model):
    class Lane(models.TextChoices):
        """The Layer-2 lane an attempt authenticated through.

        ``""`` (blank, the field default) means unattributed — no explicit
        ``agent_harness_provider`` pin was configured for the dispatch, so the
        ambient-credential default authenticated however the ``claude`` CLI's
        own login state resolved, which is unobservable from here.
        """

        SUBSCRIPTION = "subscription", "Subscription"
        METERED = "metered", "Metered"
        MANAGED = "managed", "Managed"

    class Outcome(models.TextChoices):
        """The terminal classification of a finished attempt.

        The explicit discriminator that replaces inferring success/failure from an
        overloaded ``exit_code`` + ``error``: an envelope refusal is recorded with
        ``exit_code=0`` AND a non-empty ``error``, so any reader keying on
        ``exit_code`` alone counts a refusal as a clean success. ``outcome`` is
        stamped on every :meth:`save` from the current fields, so a consumer (the
        S5 repair-burn signal) reads a first-class terminal state instead of
        re-deriving it. Blank (``""``) is an attempt still in flight — no
        ``exit_code`` recorded yet — and is neither a success nor a failure.
        """

        SUCCESS = "success", "Success"
        REFUSAL = "refusal", "Refusal"
        CRASH = "crash", "Crash"
        PARKED = "parked", "Parked"

    #: The terminal outcomes that are a FAILURE — the one predicate every failure
    #: count filters on, so the standup and the two ``checking`` surfaces can never
    #: drift back to ``exit_code > 0`` (which misses a refusal's ``0`` and a
    #: SIGKILL's ``-9``, and counts an in-flight attempt as neither).
    FAILED_OUTCOMES: ClassVar[tuple[str, ...]] = (Outcome.REFUSAL, Outcome.CRASH)

    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="attempts")
    if TYPE_CHECKING:
        # Django synthesises this at class-prep time, so a static checker cannot see it.
        task_id: int

    claim_generation = models.TextField(blank=True, default="", db_default="", editable=False)
    started_at = models.DateTimeField(default=timezone.now, editable=False, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    # A backfilled result becomes observable when recorded, even if the work ended hours before.
    outcome_recorded_at = models.DateTimeField(null=True, editable=False)
    error = models.TextField(blank=True)
    exit_code = models.IntegerField(null=True, blank=True)
    artifact_path = models.CharField(max_length=500, blank=True)
    result = models.JSONField(default=dict, blank=True)
    pending_effects = models.JSONField(null=True, blank=True)
    effects_retry_at = models.DateTimeField(null=True, blank=True)
    late_interruption = models.BooleanField(default=False, db_default=False)
    model = models.CharField(max_length=128, blank=True)
    input_tokens = models.IntegerField(null=True, blank=True)
    output_tokens = models.IntegerField(null=True, blank=True)
    cache_read_tokens = models.IntegerField(null=True, blank=True)
    cache_write_tokens = models.IntegerField(null=True, blank=True)
    # Float (not Decimal) is a recorded, accepted waiver of the float-for-money
    # anti-pattern: this is provider-cost telemetry, never invoicing. See the
    # ``float-for-money`` entry in src/teatree/quality/antipatterns.yaml.
    cost_usd = models.FloatField(null=True, blank=True)
    # Whether ``cost_usd`` is a price-table ESTIMATE (True) or a real reported figure —
    # the CLI/SDK ``total_cost_usd`` or the metered router's own reported cost passed
    # through. Default True so a row whose provenance is unknown is flagged
    # conservatively as an estimate, never presented as a vetted billed figure. ``t3
    # cost`` annotates estimated spend so a router-lane run's real cost is
    # distinguishable from a price-table guess.
    cost_is_estimated = models.BooleanField(default=True)
    # Turns RAN but their spend is unreadable. NULL tokens alone cannot say
    # this — they also mean a pre-turn park that genuinely billed nothing — so a
    # ledger reading NULL as zero silently understates the metered lane. True marks
    # the recorded spend as a FLOOR; a zero here would be a measurement nobody made.
    usage_unknown = models.BooleanField(default=False)
    num_turns = models.IntegerField(null=True, blank=True)
    # The conversation's size at its last turn, the window the served model reported, and
    # whether the CLI's ``fallback_model`` served any of it.
    context_tokens = models.PositiveIntegerField(null=True, blank=True)
    context_window_tokens = models.PositiveIntegerField(null=True, blank=True)
    model_fell_back = models.BooleanField(default=False)
    launch_url = models.URLField(max_length=500, blank=True)
    agent_session_id = models.CharField(max_length=255, blank=True)
    # The Layer-2 lane this attempt's tokens are
    # attributable to, so the two-lane cost strategy is observable.
    lane = models.CharField(max_length=16, choices=Lane.choices, blank=True, default="")
    account = models.CharField(max_length=255, blank=True, default="")
    account_owner = models.TextField(blank=True, default="", db_default="")
    account_kind = models.CharField(max_length=16, blank=True, default="", db_default="")
    # Repair-loop budget: 1-based attempt number for this attempt's
    # (ticket, normalized-phase), spanning re-queued Task rows. Auto-stamped on
    # insert; 0 only on a transient unsaved instance.
    iteration = models.PositiveIntegerField(default=0)
    # Stall detection: stable hash of this attempt's terminal reason
    # (its ``error``), normalized so transient noise does not defeat the
    # identical-failure check. Empty for a clean (non-failing) attempt.
    error_fingerprint = models.CharField(max_length=64, blank=True, default="")
    # The explicit success/refusal/crash discriminator, stamped from
    # exit_code + error on every save (see _classify_outcome). Blank while the
    # attempt is still in flight (no exit_code yet).
    outcome = models.CharField(max_length=16, choices=Outcome.choices, blank=True, default="")
    # The NAMED cause of this attempt's failure, stamped from ``error`` on every
    # save (see _classify_failure_kind). ``outcome`` says whether the attempt failed;
    # this says WHY, in the shared FailureKind vocabulary — so failures are groupable by
    # cause ("how many of these are lost leases vs real review defects?") instead of
    # needing every reader to pattern-match free text. Blank on a clean attempt.
    failure_kind = models.CharField(max_length=32, choices=FailureKind.choices, blank=True, default="")
    # Tier 3: dispatch provenance the drawer surfaces alongside model/lane.
    # reasoning_effort is the per-tier effort the spawn resolved (an EFFORT_SCALE
    # member, or blank when the tier inherits the SDK default); skills_loaded is the
    # resolved skill-bundle name list. A row written without them keeps the blank/empty
    # defaults.
    reasoning_effort = models.CharField(max_length=16, blank=True, default="")
    skills_loaded = models.JSONField(default=list, blank=True)
    selected_harness = models.CharField(max_length=128, blank=True, default="")
    selected_provider = models.CharField(max_length=128, blank=True, default="")
    selected_model = models.CharField(max_length=255, blank=True, default="")
    route_candidate_index = models.PositiveIntegerField(null=True, blank=True)
    route_source_skill = models.CharField(max_length=255, blank=True, default="")
    fallback_reason = models.TextField(blank=True, default="")
    fallback_from_attempt = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        related_name="fallback_attempts",
        null=True,
        blank=True,
    )
    # How many further polls re-derived this row's unchanged ``limit_parked:`` reason
    # after it was written (see TaskAttemptQuerySet.create). 0 on every non-park row and
    # on a park observed once, so "how long has this been parked" is a field read rather
    # than a row count over an unbounded append log.
    park_repeats = models.PositiveIntegerField(default=0)
    # The ref that keeps what this run's checkout held, and the commit of it a remote was read to hold.
    kept_ref = models.CharField(max_length=255, blank=True, default="", db_default="")
    pushed_sha = models.CharField(max_length=64, blank=True, default="", db_default="")

    objects = TaskAttemptQuerySet.as_manager()

    has_active_claim: bool
    previous_end: datetime | None  # annotation only: a page that forgets ``with_previous_end()`` raises

    class Meta:
        db_table = "teatree_taskattempt"
        indexes = (
            models.Index(
                fields=["effects_retry_at"],
                condition=models.Q(pending_effects__isnull=False),
                name="taskattempt_pending_effects",
            ),
            # Carries every column :meth:`TaskAttemptQuerySet.usage_groups` reads, so the
            # cycle-to-date spend aggregate is answered from a ~20 MB index instead of
            # scanning a table whose rows hold the (large) error / result / skills_loaded
            # payloads — `EXPLAIN QUERY PLAN` reports `SEARCH USING COVERING INDEX`. The
            # cycle filter leads so the range is the seek; the rest is what makes it cover.
            models.Index(
                fields=[
                    "started_at",
                    "model",
                    "lane",
                    "cost_is_estimated",
                    "cost_usd",
                    "input_tokens",
                    "output_tokens",
                    "cache_read_tokens",
                    "cache_write_tokens",
                    "task",
                ],
                name="taskattempt_cost_cover",
            ),
            # The metered ledger's window sum (``admission.metered_spend._window_totals``)
            # filters on exactly this pair, and it runs on EVERY admission verdict. The
            # cover index above leads on ``started_at``, so nothing seeks this predicate.
            models.Index(fields=["lane", "ended_at"], name="taskattempt_lane_ended"),
            # The dash's polled "recent outcomes" read (``dash/live.py::_outcomes``) takes the newest N
            # finished attempts. Neither index above leads on ``ended_at``, so the
            # planner scanned the whole table and sorted it into a temp B-tree on
            # every poll; partial-on-finished keeps the index to the rows the read
            # can return: SCAN + TEMP B-TREE → SEARCH.
            models.Index(
                fields=["-ended_at", "-id"],
                condition=models.Q(ended_at__isnull=False),
                name="taskattempt_recent_ended",
            ),
        )

    def __str__(self) -> str:
        return f"attempt-{self.pk or 'new'!s}"

    def save(
        self,
        force_insert: bool = False,  # noqa: FBT001, FBT002 — Django's Model.save declares these positionally; keyword-only breaks the override.
        force_update: bool = False,  # noqa: FBT001, FBT002 — Django's Model.save declares these positionally; keyword-only breaks the override.
        using: str | None = None,
        update_fields: "Iterable[str] | None" = None,
    ) -> None:
        if update_fields is not None:
            update_fields = frozenset(update_fields)
        # A partial write leaves its unselected timestamp to PostgreSQL, where concurrent measurements are visible.
        if update_fields is None or {"started_at", "ended_at"} <= update_fields:
            stamp_attempt_start(self, adding=self._state.adding)
        using = using or router.db_for_write(type(self), instance=self)
        self.outcome = self._classify_outcome()
        writes_outcome = update_fields is None or "outcome" in update_fields
        with failure_recording_time(self, using, writes_outcome=writes_outcome) as observed:
            previous_outcome = ""
            if self._state.adding and not self.late_interruption:
                self._stamp_repair_loop_fields()
            if not self._state.adding:
                previous_outcome, self.outcome_recorded_at = type(self).objects.using(using).filter(
                    pk=self.pk
                ).values_list("outcome", "outcome_recorded_at").first() or ("", None)
            self.failure_kind = self._classify_failure_kind()
            recorded = self.outcome and self.outcome != previous_outcome and writes_outcome
            if recorded:
                self.outcome_recorded_at = observed or timezone.now()
                if update_fields is not None:
                    update_fields = update_fields.union({"outcome_recorded_at"})
            super().save(
                force_insert=force_insert,
                force_update=force_update,
                using=using,
                update_fields=update_fields,
            )
        if recorded and not self.late_interruption and not self.error.startswith(PARK_ERROR_PREFIXES):
            transaction.on_commit(
                partial(
                    record_lifecycle_event,
                    LifecycleEvent(
                        kind="attempt.finished",
                        entity_id=self.pk,
                        ticket_id=self.task.ticket.pk,
                        task_id=self.task.pk,
                        cause=self.failure_kind or "success",
                        iteration=self.iteration,
                        # A late error can leave the insert-time fingerprint blank.
                        error_fingerprint=terminal_reason_fingerprint(self.error),
                        session_ref=session_ref(self.agent_session_id),
                    ),
                ),
                using=using,
            )
            transaction.on_commit(partial(record_repeat_failure, self), using=using, robust=True)

    @property
    def park_observations(self) -> int:
        return _including_first_observation(self.park_repeats)

    @property
    def display_started_at(self) -> datetime:
        """When a finished attempt started working (:func:`work_started_at`), never before the previous attempt ended.

        ``started_at`` is the insert stamp, written when the run ends, so it stays the figure only where neither an
        admission nor a claim can be measured (no stamp, or one written after the attempt ended).
        """
        if self.ended_at is None:
            return self.started_at
        marks = (work_started_at(self.task), self.previous_end)
        return max(
            (mark for mark in marks if mark is not None and mark <= self.ended_at),
            default=min(self.started_at, self.ended_at),
        )

    def _classify_failure_kind(self) -> str:
        """Name this attempt's failure cause from ``error``, blank when it did not fail.

        Keyed on ``error`` rather than ``exit_code`` for the same reason ``outcome`` is
        not: an envelope refusal is recorded with ``exit_code=0`` AND a non-empty error,
        so an ``exit_code``-only reader would classify a refusal as a clean run. An
        attempt still in flight has no error yet and is left blank.
        """
        if not self.error.strip():
            return ""
        return classify_failure(self.error)

    def _classify_outcome(self) -> str:
        """Derive the terminal outcome from ``exit_code`` + ``error``.

        The single classification rule every reader shares: a genuine success is
        ``exit_code == 0`` with NO error; an envelope refusal is ``exit_code == 0``
        WITH an error; any non-zero exit is a crash. A ``None`` exit_code is an
        attempt still in flight — left blank, classified as neither. Recomputed on
        every save (not just insert) because the terminal fields are typically
        written when the attempt completes, after the in-flight row was inserted.
        """
        if self.exit_code is None:
            return ""
        if self.error.startswith(PARK_ERROR_PREFIXES):
            return self.Outcome.PARKED
        if self.exit_code == 0:
            return self.Outcome.REFUSAL if self.error else self.Outcome.SUCCESS
        return self.Outcome.CRASH

    @property
    def effective_tokens(self) -> float | None:
        """GitHub's ET formula for this attempt: ``m*(1*I + 0.1*C + 4*O)``.

        ``None`` when no token counts were ever captured (the run never
        reached a billed SDK turn) — mirrors ``cost_usd``'s null-when-uncaptured
        contract rather than reporting a misleading 0.
        """
        if self.input_tokens is None and self.output_tokens is None and self.cache_read_tokens is None:
            return None
        AttemptUsage = cast("type[AttemptUsage]", get("cost", "AttemptUsage"))  # noqa: N806 — PascalCase binds a runtime-resolved model class, matching its class name
        return AttemptUsage(
            model=self.model or None,
            reported_cost_usd=self.cost_usd,
            input_tokens=self.input_tokens or 0,
            output_tokens=self.output_tokens or 0,
            cache_read_tokens=self.cache_read_tokens or 0,
            cache_write_tokens=self.cache_write_tokens or 0,
            lane=self.lane,
        ).effective_tokens

    def cannot_continue_its_conversation(self) -> bool:
        """Whether resuming this attempt's conversation hits a wall a fresh one avoids."""
        rolled_over = isinstance(self.result, dict) and bool(self.result.get(ROLLED_OVER_KEY))
        if self.model_fell_back or rolled_over:
            return True
        return not fits_its_window(self.context_tokens, self.context_window_tokens)

    def _stamp_repair_loop_fields(self) -> None:
        """Stamp the iteration counter and error fingerprint on insert."""
        if not self.error_fingerprint:
            self.error_fingerprint = terminal_reason_fingerprint(self.error)
        if not self.iteration and self.task_id:
            self.iteration = next_repair_iteration(self)
