"""DB-configured autonomous loop.

A :class:`Loop` row is the durable definition of one autonomous loop: a unique ``name``,
exactly one of ``prompt`` (a nullable FK to a reusable
:class:`teatree.core.models.prompt.Prompt`, the instruction to run the loop's work) or
``script`` (a path to the entry point that runs it), its cadence, the tri-state
``enabled`` MANUAL OVERRIDE, and ``last_run_at``, the cadence anchor. The loop's logic
stays in its existing Python code; ``prompt``/``script`` only say how to invoke it, so
the row carries config + cadence, not behaviour. ``run_in_sub_agent`` toggles sub-agent
dispatch, ``description`` is human context, and ``overlay`` names the backend the loop
runs against (generically — the stored value is a backend name, not a hard-coded
overlay).

Every loop is autonomous — its own row, its own cadence. There is no single
shared tick: each enabled loop runs on its own schedule as its own
native Claude ``/loop`` firing ``loops_tick --loop <name>``. Cadence is
expressed three ways: ``delay_seconds`` is a fixed interval
between runs (e.g. ``inbox`` every 60s); ``daily_at`` is a once-per-day local
time (e.g. ``news`` at 08:00, ``dream`` at night) that overrides the interval,
making the loop due once per day on or after that wall-clock time; with neither
set (both ``None``) the loop is due every tick.

A never-run loop is due immediately (interval / every-tick) or at its first
scheduled time (daily), so a fresh install fires without waiting a whole window.

``enabled`` is the manual layer and nothing else. ``None`` — the normal state — means "no
opinion, the preset decides". ``True``/``False`` is a deliberate human intervention that
outranks the preset, carries the REASON it was set, and is NEVER cleared by anything but a
person: an override that happens to agree with today's preset still binds tomorrow's, so
clearing it silently would lose exactly the information that makes it an override.
``override_expected_lift_at`` is ADVISORY — it is what the watcher reminds against, never
a TTL anything enforces.

``colleague_facing`` marks the loops that reach a colleague on the owner's
behalf. It is narrower than the ``colleague`` reach tag each ``MiniLoop`` declares in
code and stays a strict subset of it — ``review`` reaches colleagues yet
deliberately keeps running when the owner is away, so self-review does not stall. The
flag is a REPORTING axis (``t3 doctor``'s stale-override finding names the
colleague-facing loops a held mode masks off); which loops actually run is decided
solely by the active :class:`~teatree.core.models.Mode`'s own ``entries`` table.
"""

import datetime as dt
from enum import StrEnum
from typing import TYPE_CHECKING, ClassVar

from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Case, F, FloatField, Value, When
from django.utils import timezone

from teatree.core.models.loop_state import LoopState
from teatree.core.models.question_actions import RECORDED_RULE_ACTION

if TYPE_CHECKING:
    from teatree.core.models.deferred_question import DeferredQuestion

_SECONDS_PER_DAY = 24 * 3600
_INTERVAL_WORDS = {_SECONDS_PER_DAY: "daily", 7 * _SECONDS_PER_DAY: "weekly"}
_INTERVAL_UNITS = ((_SECONDS_PER_DAY, "day"), (3600, "hour"), (60, "minute"))
_TICK_COST_EWMA_ALPHA = 0.2
OFF_LIVE_TICK_NAMES = frozenset({"dream", "directive_loop"})
OFF_LIVE_TICK_WAKE_SECONDS = 600


#: Loops folded into another loop or removed: a stored row stays unread, and a held-loop list naming one is skipped.
REMOVED_LOOP_NAMES: frozenset[str] = frozenset(
    {
        "dm_sweep",
        "ratchet_repair",
        "issue_disposition",
        "triage_assessor",
        "idle_stack_reaper",
        "local_stack_queue",
        "devops_thread",
    }
)


class OverrideLift(StrEnum):
    LIFTED = "lifted"
    NOT_AN_ADMIN = "not_an_admin"
    ANOTHER_STANDS = "another_stands"
    NONE_STANDS = "none_stands"


def _chosen_by_an_admin(answer: "DeferredQuestion") -> bool:
    if answer.answered_by_an_admin:
        return True
    by_agent = answer.answered_at is not None and answer.resolved_via == answer.ResolvedVia.AGENT
    return by_agent and answer.audits.filter(action=RECORDED_RULE_ACTION).exists()


class LoopManager(models.Manager["Loop"]):
    """Read/transition surface each loop tick uses to drive the autonomous loops."""

    def get_queryset(self) -> models.QuerySet["Loop"]:
        return super().get_queryset().exclude(name__in=REMOVED_LOOP_NAMES)

    def mark_run(self, name: str, ts: dt.datetime) -> None:
        """Stamp ``last_run_at = ts`` for *name* — the cadence bump after a run.

        A direct ``update`` so the cadence anchor moves without touching
        ``updated_at`` (which tracks config edits, not runs). ``last_attempt_at``
        moves with it: a run IS an attempt, so no caller can advance the cadence
        anchor while leaving the liveness one behind.
        """
        self.filter(name=name).update(last_run_at=ts, last_attempt_at=ts)

    def request_wake(self, name: str, ts: dt.datetime) -> "Loop | None":
        """Ask *name* to tick before its cadence: stamp ``woken_at``; the loop it woke, or ``None`` when it has no row.

        A plain ``update``, so a burst of wakes only moves one timestamp and the tick that consumes
        it (its anchor claim moves ``last_run_at`` past it) runs once however many wakes came in.
        """
        if not self.filter(name=name).update(woken_at=ts):
            return None
        return self.filter(name=name).first()

    def mark_attempted(self, name: str, ts: dt.datetime) -> None:
        """Stamp ``last_attempt_at = ts`` — a tick EXECUTED, whatever it produced.

        The half of the anchor a pass may never withhold. ``dream`` withholds
        ``last_run_at`` on a pass that did not stamp success (retry-until-success),
        which is right for the cadence and wrong for a liveness reader: a loop driven
        every 10 minutes would look frozen. Attempts are stamped BEFORE the pass runs,
        so a pass killed at its deadline still records that it ran.
        """
        self.filter(name=name).update(last_attempt_at=ts)

    def record_deadline_kill(self, name: str) -> int:
        """One more tick of *name* killed at its deadline; returns how many in a row."""
        self.filter(name=name).update(consecutive_deadline_kills=F("consecutive_deadline_kills") + 1)
        return self.filter(name=name).values_list("consecutive_deadline_kills", flat=True).first() or 0

    def clear_deadline_kills(self, name: str) -> None:
        self.filter(name=name).exclude(consecutive_deadline_kills=0).update(consecutive_deadline_kills=0)

    def record_tick_cost(self, name: str, *, cpu_seconds: float, found_work: bool) -> int:
        """Blend one tick's CPU into the idle or busy EWMA of *name*; returns the rows updated.

        The sole writer of the cost columns: one ``UPDATE`` whose first sample is taken as is,
        so concurrent ticks never lose each other's sample the way a read-modify-``save`` would,
        and ``updated_at`` (config edits) stays put.
        """
        column = "busy_cpu_seconds" if found_work else "idle_cpu_seconds"
        blended = Case(
            When(**{f"{column}__isnull": True}, then=Value(cpu_seconds)),
            default=F(column) * (1 - _TICK_COST_EWMA_ALPHA) + Value(cpu_seconds) * _TICK_COST_EWMA_ALPHA,
            output_field=FloatField(),
        )
        return self.filter(name=name).update(**{column: blended})

    def mark_run_if_unchanged(self, name: str, *, previous_last_run_at: dt.datetime | None, now: dt.datetime) -> bool:
        """Atomically claim the cadence anchor: bump ``last_run_at`` iff still ``previous_last_run_at``.

        The lost-update guard against a double-drive:
        two ticks that read the SAME ``last_run_at`` would each build
        the loop's jobs and each ``mark_run``, dispatching the loop twice. This is
        the same compare-and-swap shape as
        :meth:`LoopLeaseQuerySet.acquire` — a single conditional ``UPDATE`` whose
        ``WHERE`` matches only when the anchor is still the value the caller read,
        so exactly one of N racing ticks updates 1 row and wins. Django renders
        ``last_run_at=None`` as ``IS NULL``, so the never-run (NULL) anchor is
        handled by the same predicate (``IS NOT DISTINCT FROM``). Returns ``True``
        iff this caller won (updated 1 row).
        """
        won = self.filter(name=name, last_run_at=previous_last_run_at).update(last_run_at=now, last_attempt_at=now)
        return won == 1

    def release_held_run_if_unchanged(
        self, name: str, *, claimed_at: dt.datetime, previous_last_run_at: dt.datetime | None
    ) -> bool:
        return self.filter(name=name, last_run_at=claimed_at).update(last_run_at=previous_last_run_at) == 1

    def set_manual_override(
        self,
        name: str,
        *,
        runs: bool | None,
        reason: str = "",
        expected_lift_at: dt.datetime | None = None,
    ) -> int:
        """The SOLE writer of the manual layer; returns the rows updated.

        *runs* ``None`` lifts the override and hands the loop back to the preset. Setting
        one REQUIRES a reason: without it nothing can ever judge whether the override still
        applies, so the only possible policy would be a timer — which is the thing A6 got
        wrong. *expected_lift_at* is advisory: the watcher reminds against it and nothing
        enforces it.
        """
        if runs is not None and not reason.strip():
            msg = f"a manual override on {name!r} must carry the reason it was set"
            raise ValueError(msg)
        return self.filter(name=name).update(
            enabled=runs,
            override_reason=reason.strip() if runs is not None else "",
            override_set_at=timezone.now() if runs is not None else None,
            override_expected_lift_at=expected_lift_at if runs is not None else None,
        )

    def lift_override(self, name: str, *, set_at: dt.datetime | None, answer: "DeferredQuestion") -> OverrideLift:
        """The one lift on a card's answer: an admin's, of the override set at exactly *set_at*; any other stands."""
        if not _chosen_by_an_admin(answer):
            return OverrideLift.NOT_AN_ADMIN
        with transaction.atomic():
            loop = self.select_for_update().filter(name=name).first()
            if loop is None or loop.enabled is None:
                return OverrideLift.NONE_STANDS
            if loop.override_set_at != set_at:
                return OverrideLift.ANOTHER_STANDS
            self.set_manual_override(name, runs=None)
        return OverrideLift.LIFTED

    @staticmethod
    def hold(name: str) -> None:
        """Durably hold *name* — the emergency brake, above every other layer."""
        LoopState.objects.disable(name)

    @staticmethod
    def release(name: str) -> None:
        """Lift a hold on *name*; the preset (or a manual override) decides again."""
        LoopState.objects.enable(name)


def _interval_in_words(seconds: int) -> str:
    if seconds in _INTERVAL_WORDS:
        return _INTERVAL_WORDS[seconds]
    count, unit = next(
        ((seconds // size, unit) for size, unit in _INTERVAL_UNITS if seconds >= size and seconds % size == 0),
        (seconds, "second"),
    )
    return f"every {unit}" if count == 1 else f"every {count} {unit}s"


class Loop(models.Model):
    """One row per autonomous loop carrying its config and cadence anchor."""

    name = models.CharField(max_length=64, unique=True)
    prompt = models.ForeignKey(
        "core.Prompt",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="loops",
    )
    script = models.CharField(max_length=255, blank=True, default="")
    run_in_sub_agent = models.BooleanField(default=True)
    description = models.TextField(blank=True, default="")
    overlay = models.CharField(max_length=64, blank=True, default="")
    delay_seconds = models.PositiveIntegerField(null=True, blank=True)
    daily_at = models.TimeField(null=True, blank=True)
    #: The MANUAL override layer: ``None`` = the preset decides; ``True``/``False`` = a human said so.
    enabled = models.BooleanField(null=True, blank=True, default=None)
    override_reason = models.TextField(blank=True, default="")
    override_set_at = models.DateTimeField(null=True, blank=True)
    #: When the owner EXPECTS to lift it — what the watcher reminds against, never a TTL.
    override_expected_lift_at = models.DateTimeField(null=True, blank=True)
    colleague_facing = models.BooleanField(default=False)
    last_run_at = models.DateTimeField(null=True, blank=True)
    #: The last wake request; the loop is woken while this is later than ``last_run_at``.
    woken_at = models.DateTimeField(null=True, blank=True)
    #: When a tick last EXECUTED, whatever it produced — the anchor no pass may withhold.
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    #: Ticks killed at their deadline in a row; a tick that completes resets it.
    consecutive_deadline_kills = models.PositiveIntegerField(default=0)
    #: EWMA of the CPU a worker tick of this loop spends when it finds nothing / something to do.
    idle_cpu_seconds = models.FloatField(null=True, blank=True)
    busy_cpu_seconds = models.FloatField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects: ClassVar[LoopManager] = LoopManager()

    #: Fewest seconds between a run and the next one a wake brings forward, so wakes cost a bounded number of ticks.
    WAKE_FLOOR_SECONDS: ClassVar[int] = 60

    class Meta:
        db_table = "teatree_loop"
        ordering: ClassVar = ["name"]
        constraints: ClassVar = [
            models.CheckConstraint(
                condition=(models.Q(prompt__isnull=True, script__gt="") | models.Q(prompt__isnull=False, script="")),
                name="loop_prompt_xor_script",
            ),
            models.CheckConstraint(
                condition=models.Q(script="") | models.Q(delay_seconds__isnull=False),
                name="loop_script_requires_delay",
            ),
        ]

    def __str__(self) -> str:
        override = "no override" if self.enabled is None else f"forced {'on' if self.enabled else 'off'}"
        return f"loop<{self.name} {override} {self.cadence_label}>"

    def clean(self) -> None:
        """Exactly one of ``prompt`` (FK) / ``script``; a script loop carries an interval."""
        if (self.prompt_id is not None) == bool(self.script):  # ty: ignore[unresolved-attribute]
            msg = "Set exactly one of prompt or script."
            raise ValidationError(msg)
        if self.script and self.delay_seconds is None:
            msg = "A script loop requires a delay_seconds interval."
            raise ValidationError(msg)

    @property
    def cadence_label(self) -> str:
        """Human cadence — ``daily 08:00`` scheduled, ``every 15 minutes`` interval, else ``every tick``."""
        if self.daily_at is not None:
            return f"daily {self.daily_at.strftime('%H:%M')}"
        if self.delay_seconds is None:
            return "every tick"
        return _interval_in_words(self.delay_seconds)

    @property
    def cadence_seconds(self) -> int | None:
        """The declared cadence in seconds — ``None`` for an every-tick loop.

        The same precedence :attr:`cadence_label` renders, because it is the same
        question: every shipped daily row carries a ``delay_seconds`` too (the
        ``loop_script_requires_delay`` constraint), and the slot is what decides when
        it fires. Scaling anything to the stored interval instead would read a daily
        loop's cadence off a column its schedule overrides.
        """
        if self.daily_at is not None:
            return _SECONDS_PER_DAY
        return self.delay_seconds

    @property
    def idle_core_share(self) -> float | None:
        """The fraction of one core spent on idle ticks at the effective wake rate."""
        cadence = OFF_LIVE_TICK_WAKE_SECONDS if self.name in OFF_LIVE_TICK_NAMES else self.cadence_seconds
        if self.idle_cpu_seconds is None or not cadence:
            return None
        return self.idle_cpu_seconds / cadence

    def seconds_since_run(self, now: dt.datetime) -> float | None:
        """Seconds since the last run, or ``None`` when the loop never ran."""
        if self.last_run_at is None:
            return None
        return (now - self.last_run_at).total_seconds()

    @property
    def is_woken(self) -> bool:
        """True while a wake request is later than the last run: the next tick has not consumed it yet."""
        return self.woken_at is not None and (self.last_run_at is None or self.woken_at > self.last_run_at)

    def is_due(self, now: dt.datetime) -> bool:
        """True when the loop is due on its cadence (interval, daily or every tick), or a wake brought it forward."""
        if self.daily_at is not None:
            return self._daily_due(now, self.daily_at)
        if self.delay_seconds is None:
            return True
        elapsed = self.seconds_since_run(now)
        if elapsed is None or elapsed >= self.delay_seconds:
            return True
        return self.is_woken and elapsed >= self.WAKE_FLOOR_SECONDS

    def next_run_at(self, now: dt.datetime | None = None) -> dt.datetime | None:
        """When the loop is next due — interval anchor or the daily slot, judged at *now* (default: the clock).

        ``None`` for an interval loop that has never run (no anchor yet) and for
        a cadence-less loop (no interval, due every tick). A daily loop that is due
        at *now* answers today's slot, at or before *now*, so this never disagrees
        with :meth:`is_due`.
        """
        if self.daily_at is not None:
            return self._next_daily(timezone.now() if now is None else now, self.daily_at)
        if self.last_run_at is None or self.delay_seconds is None:
            return None
        seconds = min(self.delay_seconds, self.WAKE_FLOOR_SECONDS) if self.is_woken else self.delay_seconds
        return self.last_run_at + dt.timedelta(seconds=seconds)

    def _daily_due(self, now: dt.datetime, daily_at: dt.time) -> bool:
        """Daily-scheduled due gate: due once per day on/after *daily_at* local.

        *daily_at* is passed in rather than re-read off ``self``: the caller has already
        proved the nullable column non-null, and threading the value keeps that
        guarantee visible in the signature instead of re-deriving it here.
        """
        now_local = self._as_local(now)
        if now_local.time() < daily_at:
            return False
        if self.last_run_at is None:
            return True
        return self._as_local(self.last_run_at).date() < now_local.date()

    def _next_daily(self, now: dt.datetime, daily_at: dt.time) -> dt.datetime:
        """The daily slot the loop next runs at: today's when it is still ahead or not yet run, else tomorrow's.

        Today's slot is also the answer once it has passed on a day the loop has not
        run, because the loop is due then. Answering tomorrow's slot there would cost a
        loop that missed today's slot (its chain re-created after the slot, or a held
        tick handing its anchor back) that day's run.

        Each candidate slot is built as ``date + daily_at`` via
        :func:`django.utils.timezone.make_aware`, not by mutating *now*:
        ``now_local.replace(hour=…)`` would carry *now*'s UTC offset (and DST
        ``fold``) onto the target wall-clock even when it lands on the other
        side of a DST transition, and rolling to "tomorrow" with a 24h
        ``timedelta`` would drift by the transition hour. Resolving the offset
        from the active zone at the target instant keeps a non-UTC ``TIME_ZONE``
        correct across spring-forward / fall-back (with ``TIME_ZONE="UTC"``, the
        project default, there is no transition and the result is unchanged).
        """
        now_local = self._as_local(now)
        runs_today = now_local.time() < daily_at or self._daily_due(now, daily_at)
        day = now_local.date() if runs_today else now_local.date() + dt.timedelta(days=1)
        naive_slot = dt.datetime.combine(day, daily_at)
        if timezone.is_aware(now_local):
            return timezone.make_aware(naive_slot, timezone.get_current_timezone())
        return naive_slot

    @staticmethod
    def _as_local(when: dt.datetime) -> dt.datetime:
        """Local-zone view of *when* (pass a naive datetime through untouched)."""
        return timezone.localtime(when) if timezone.is_aware(when) else when
