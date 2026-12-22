"""DB-configured autonomous loop model.

Each loop is its own autonomous row with its own cadence — a fixed
``delay_seconds`` interval or a ``daily_at`` once-per-day wall-clock time. These
tests pin the cadence gate (interval + daily), the manager surface, and the
one-time seed of the autonomous loop set. Integration-first against the real DB;
``demo-*`` names never collide with the seeded production loop names.
"""

import datetime as dt
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from teatree.core.models import Loop, Prompt
from teatree.loops.seed import DEFAULT_LOOPS, seed_default_loops_and_prompts


def _prompt(name: str = "demo-prompt", body: str = "do x") -> Prompt:
    """A reusable :class:`Prompt` row for loops under test (FK target).

    Idempotent by name so several loops in one test can share one prompt (the FK
    is many-loops→one-prompt) without tripping the unique-name constraint.
    """
    prompt, _ = Prompt.objects.get_or_create(name=name, defaults={"body": body})
    return prompt


class TestLoopDefaults(TestCase):
    def test_a_fresh_row_carries_no_manual_override(self) -> None:
        loop = Loop.objects.create(name="demo-x", delay_seconds=300, prompt=_prompt("p-x"))
        assert loop.enabled is None
        assert loop.last_run_at is None
        assert loop.daily_at is None

    def test_str_describes_name_state_and_cadence(self) -> None:
        loop = Loop.objects.create(name="demo-ship", delay_seconds=300, prompt=_prompt("p-ship"))
        rendered = str(loop)
        assert "demo-ship" in rendered
        assert "no override" in rendered
        assert "every 5 minutes" in rendered


class TestLoopAdditiveFields(TestCase):
    """Phase 0 additive fields default to empty/true with zero behaviour change."""

    def test_script_run_in_sub_agent_description_overlay_defaults(self) -> None:
        loop = Loop.objects.create(name="demo-add", delay_seconds=300, prompt=_prompt("p-add"))
        assert loop.script == ""
        assert loop.run_in_sub_agent is True
        assert loop.description == ""
        assert loop.overlay == ""

    def test_script_only_loop_round_trips(self) -> None:
        Loop.objects.create(name="demo-script", delay_seconds=60, prompt=None, script="src/teatree/loops/demo/loop.py")
        reloaded = Loop.objects.get(name="demo-script")
        assert reloaded.script == "src/teatree/loops/demo/loop.py"
        assert reloaded.prompt_id is None

    def test_overlay_stores_backend_name_generically(self) -> None:
        Loop.objects.create(name="demo-overlay", delay_seconds=60, prompt=_prompt("p-ov"), overlay="some-backend")
        assert Loop.objects.get(name="demo-overlay").overlay == "some-backend"

    def test_run_in_sub_agent_can_be_disabled(self) -> None:
        Loop.objects.create(name="demo-inline", delay_seconds=60, prompt=_prompt("p-in"), run_in_sub_agent=False)
        assert Loop.objects.get(name="demo-inline").run_in_sub_agent is False

    def test_colleague_facing_defaults_false(self) -> None:
        loop = Loop.objects.create(name="demo-colleague-default", delay_seconds=300, prompt=_prompt("p-cf-default"))
        assert loop.colleague_facing is False

    def test_colleague_facing_can_be_set_true(self) -> None:
        Loop.objects.create(
            name="demo-colleague-true", delay_seconds=300, prompt=_prompt("p-cf-true"), colleague_facing=True
        )
        assert Loop.objects.get(name="demo-colleague-true").colleague_facing is True


class TestLoopNullableDelay(TestCase):
    """``delay_seconds`` is nullable for prompt loops that run every tick."""

    def test_delay_seconds_may_be_null(self) -> None:
        Loop.objects.create(name="demo-null", prompt=_prompt("p-null"), delay_seconds=None)
        assert Loop.objects.get(name="demo-null").delay_seconds is None

    def test_is_due_true_when_no_cadence_at_all(self) -> None:
        loop = Loop.objects.create(name="demo-no-cadence", prompt=_prompt("p-nc1"), delay_seconds=None)
        assert loop.is_due(timezone.now()) is True

    def test_cadence_label_handles_null_delay(self) -> None:
        loop = Loop.objects.create(name="demo-no-cadence", prompt=_prompt("p-nc2"), delay_seconds=None)
        assert loop.cadence_label == "every tick"

    def test_next_run_at_handles_null_delay(self) -> None:
        loop = Loop.objects.create(name="demo-no-cadence", prompt=_prompt("p-nc3"), delay_seconds=None)
        assert loop.next_run_at() is None


class TestLoopPromptScriptXor(TestCase):
    """Exactly one of ``prompt`` (FK) / ``script`` is set, enforced at clean() and in the DB."""

    def test_clean_rejects_both_prompt_and_script(self) -> None:
        loop = Loop(name="demo-both", delay_seconds=60, prompt=_prompt("p-both"), script="run.py")
        with pytest.raises(ValidationError):
            loop.full_clean()

    def test_clean_rejects_neither_prompt_nor_script(self) -> None:
        loop = Loop(name="demo-neither", delay_seconds=60, prompt=None, script="")
        with pytest.raises(ValidationError):
            loop.full_clean()

    def test_clean_rejects_script_with_null_delay(self) -> None:
        loop = Loop(name="demo-script-no-delay", delay_seconds=None, prompt=None, script="run.py")
        with pytest.raises(ValidationError):
            loop.full_clean()

    def test_clean_accepts_prompt_only(self) -> None:
        loop = Loop(name="demo-prompt-only", delay_seconds=60, prompt=_prompt("p-only"), script="")
        loop.full_clean()

    def test_clean_accepts_script_only_with_delay(self) -> None:
        loop = Loop(name="demo-script-only", delay_seconds=60, prompt=None, script="run.py")
        loop.full_clean()

    def test_db_constraint_rejects_both(self) -> None:
        prompt = _prompt("p-both-db")
        with pytest.raises(IntegrityError), transaction.atomic():
            Loop.objects.create(name="demo-both-db", delay_seconds=60, prompt=prompt, script="run.py")

    def test_db_constraint_rejects_neither(self) -> None:
        with pytest.raises(IntegrityError), transaction.atomic():
            Loop.objects.create(name="demo-neither-db", delay_seconds=60, prompt=None, script="")

    def test_db_constraint_rejects_script_without_delay(self) -> None:
        with pytest.raises(IntegrityError), transaction.atomic():
            Loop.objects.create(name="demo-script-no-delay-db", delay_seconds=None, prompt=None, script="run.py")

    def test_clean_and_db_constraints_reject_the_same_shapes(self) -> None:
        """``clean()`` and the two ``CheckConstraint``s are one predicate in two idioms.

        The model expresses the prompt-XOR-script and script-requires-delay rules
        twice — Python ``clean()`` (the ``full_clean`` path) and DB
        ``CheckConstraint``s in a different idiom — so they can silently drift. This
        pins that they AGREE: every invalid shape one gate rejects, the other
        rejects too (else a row could pass one and fail the far one), and a valid
        shape passes BOTH (anti-vacuity — the rejections are of real invalidity).
        """
        invalid_shapes = (
            ("both", True, "run.py", 60),  # prompt AND script → XOR violated
            ("neither", False, "", 60),  # prompt NOR script → XOR violated
            ("script-no-delay", False, "run.py", None),  # script but no interval
        )
        for label, with_prompt, script, delay in invalid_shapes:
            prompt = _prompt(f"p-agree-{label}") if with_prompt else None
            fields = {"script": script, "delay_seconds": delay, "prompt": prompt}
            with pytest.raises(ValidationError):
                Loop(name=f"demo-clean-{label}", **fields).full_clean()
            with pytest.raises(IntegrityError), transaction.atomic():
                Loop.objects.create(name=f"demo-db-{label}", **fields)
        valid = {"script": "run.py", "delay_seconds": 60, "prompt": None}
        Loop(name="demo-agree-ok-clean", **valid).full_clean()
        Loop.objects.create(name="demo-agree-ok-db", **valid)


class TestLoopIntervalCadence(TestCase):
    def test_never_run_loop_is_due_no_age_no_next(self) -> None:
        now = timezone.now()
        loop = Loop.objects.create(name="demo-new", delay_seconds=300, prompt=_prompt())
        assert loop.seconds_since_run(now) is None
        assert loop.is_due(now) is True
        assert loop.next_run_at() is None
        assert loop.cadence_label == "every 5 minutes"

    def test_recently_run_not_due_until_delay_elapses(self) -> None:
        now = timezone.now()
        loop = Loop.objects.create(
            name="demo-fresh", delay_seconds=300, prompt=_prompt(), last_run_at=now - dt.timedelta(seconds=120)
        )
        assert loop.is_due(now) is False
        loop.last_run_at = now - dt.timedelta(seconds=301)
        assert loop.is_due(now) is True

    def test_next_run_at_is_last_plus_delay(self) -> None:
        now = timezone.now()
        loop = Loop.objects.create(name="demo-next", delay_seconds=300, prompt=_prompt(), last_run_at=now)
        assert loop.next_run_at() == now + dt.timedelta(seconds=300)


@override_settings(USE_TZ=True, TIME_ZONE="UTC")
class TestLoopDailyCadence(TestCase):
    def _at(self, hour: int, minute: int = 0) -> dt.datetime:
        return dt.datetime(2026, 6, 16, hour, minute, tzinfo=dt.UTC)

    def test_cadence_label_shows_daily_time(self) -> None:
        loop = Loop.objects.create(name="demo-daily", delay_seconds=86400, prompt=_prompt(), daily_at=dt.time(8, 0))
        assert loop.cadence_label == "daily 08:00"

    def test_never_run_not_due_before_scheduled_time(self) -> None:
        loop = Loop.objects.create(name="demo-daily", delay_seconds=86400, prompt=_prompt(), daily_at=dt.time(8, 0))
        assert loop.is_due(self._at(7)) is False

    def test_never_run_due_after_scheduled_time(self) -> None:
        loop = Loop.objects.create(name="demo-daily", delay_seconds=86400, prompt=_prompt(), daily_at=dt.time(8, 0))
        assert loop.is_due(self._at(9)) is True

    def test_not_due_again_after_running_today(self) -> None:
        loop = Loop.objects.create(
            name="demo-daily", delay_seconds=86400, prompt=_prompt(), daily_at=dt.time(8, 0), last_run_at=self._at(8, 1)
        )
        assert loop.is_due(self._at(9)) is False

    def test_due_next_day_after_scheduled_time(self) -> None:
        loop = Loop.objects.create(
            name="demo-daily", delay_seconds=86400, prompt=_prompt(), daily_at=dt.time(8, 0), last_run_at=self._at(8, 1)
        )
        tomorrow_9 = (self._at(8, 1) + dt.timedelta(days=1)).replace(hour=9, minute=0)
        assert loop.is_due(tomorrow_9) is True

    def test_next_run_at_returns_a_datetime(self) -> None:
        loop = Loop.objects.create(name="demo-daily", delay_seconds=86400, prompt=_prompt(), daily_at=dt.time(8, 0))
        assert loop.next_run_at() is not None

    def test_a_never_run_loop_past_its_slot_is_next_due_at_todays_slot(self) -> None:
        loop = Loop(name="demo-daily", delay_seconds=86400, daily_at=dt.time(8, 0))
        assert loop.next_run_at(self._at(15, 41)) == self._at(8)

    def test_a_loop_whose_anchor_is_from_yesterday_is_next_due_at_todays_passed_slot(self) -> None:
        loop = Loop(
            name="demo-daily",
            delay_seconds=86400,
            daily_at=dt.time(8, 0),
            last_run_at=self._at(8) - dt.timedelta(days=1),
        )
        assert loop.next_run_at(self._at(9, 38)) == self._at(8)

    def test_a_loop_that_ran_today_is_next_due_tomorrow(self) -> None:
        loop = Loop(name="demo-daily", delay_seconds=86400, daily_at=dt.time(8, 0), last_run_at=self._at(8, 1))
        assert loop.next_run_at(self._at(9)) == self._at(8) + dt.timedelta(days=1)

    def test_next_run_at_never_disagrees_with_is_due(self) -> None:
        yesterday = self._at(8, 1) - dt.timedelta(days=1)
        rows = [
            Loop(name="demo-a", delay_seconds=86400, daily_at=dt.time(8, 0)),
            Loop(name="demo-b", delay_seconds=86400, daily_at=dt.time(8, 0), last_run_at=yesterday),
            Loop(name="demo-c", delay_seconds=86400, daily_at=dt.time(8, 0), last_run_at=self._at(8, 1)),
            Loop(name="demo-d", delay_seconds=300, last_run_at=self._at(7)),
            Loop(name="demo-e", delay_seconds=300, last_run_at=self._at(8, 58)),
            Loop(name="demo-f", delay_seconds=300),
            Loop(name="demo-g"),
            Loop(name="demo-h", last_run_at=self._at(8, 58)),
        ]
        for now in (self._at(7), self._at(8), self._at(9), self._at(23, 59)):
            for loop in rows:
                upcoming = loop.next_run_at(now)
                assert loop.is_due(now) == (upcoming is None or upcoming <= now), (loop.name, now)


@override_settings(USE_TZ=True, TIME_ZONE="Europe/Berlin")
class TestLoopDailyCadenceDstSafe(TestCase):
    """The daily slot's offset comes from the zone rules, not from *now* (DST).

    ``next_run_at`` for a daily loop must resolve ``daily_at``'s wall-clock at the
    slot's OWN instant. Building it by mutating *now* (``now_local.replace(hour=…)``)
    carries *now*'s UTC offset and DST ``fold`` onto the target, so during the
    fall-back overlap — when *now* itself sits on the ``fold=1`` side — the
    ambiguous slot resolves to the SECOND (one-hour-late) occurrence. The DST-safe
    slot is the FIRST (earlier) occurrence, the sooner "next" firing. With the
    project default ``TIME_ZONE="UTC"`` there is no transition and nothing changes;
    this pins the behaviour for a non-UTC install.
    """

    def test_ambiguous_fall_back_slot_takes_the_earlier_occurrence(self) -> None:
        # Europe/Berlin fall-back 2026-10-25: 03:00 local → 02:00 local, so
        # 02:00-02:59 is ambiguous (+02:00 first pass, +01:00 second pass).
        loop = Loop.objects.create(name="demo-dst", delay_seconds=86400, prompt=_prompt(), daily_at=dt.time(2, 45))
        # now = 01:30 UTC → Berlin 02:30 fold=1 (second pass); 02:30 < 02:45, so
        # the slot is today's 02:45 wall-clock.
        now = dt.datetime(2026, 10, 25, 1, 30, tzinfo=dt.UTC)
        with patch("teatree.core.models.loop.timezone.now", return_value=now):
            slot = loop.next_run_at()
        assert slot is not None
        # DST-safe: 02:45 +02:00 (first occurrence) = 00:45 UTC. The mutate-now
        # bug would carry now's fold=1 offset (+01:00) → 01:45 UTC.
        assert slot.astimezone(dt.UTC) == dt.datetime(2026, 10, 25, 0, 45, tzinfo=dt.UTC)

    def test_next_slot_rolls_to_tomorrows_wall_clock_not_plus_24h(self) -> None:
        # After the slot has passed today, the next firing is TOMORROW at the same
        # wall-clock — resolved on tomorrow's date, not now + a rigid 24h that would
        # drift by the transition hour across a DST boundary. 08:00 is unambiguous
        # on both sides, so the assertion is a clean wall-clock identity.
        # now = 2026-10-25 10:00 Berlin (after 08:00, standard time +01:00 post-fallback); today's run is done.
        now = dt.datetime(2026, 10, 25, 9, 0, tzinfo=dt.UTC)  # 10:00 Berlin
        loop = Loop.objects.create(
            name="demo-dst-roll",
            delay_seconds=86400,
            prompt=_prompt(),
            daily_at=dt.time(8, 0),
            last_run_at=now - dt.timedelta(hours=1),
        )
        with patch("teatree.core.models.loop.timezone.now", return_value=now):
            slot = loop.next_run_at()
        assert slot is not None
        assert timezone.localtime(slot).date() == dt.date(2026, 10, 26)
        assert timezone.localtime(slot).time() == dt.time(8, 0)


class TestLoopManager(TestCase):
    def test_mark_run_sets_last_run_at(self) -> None:
        Loop.objects.create(name="demo-mark", delay_seconds=60, prompt=_prompt())
        ts = timezone.now()
        Loop.objects.mark_run("demo-mark", ts)
        assert Loop.objects.get(name="demo-mark").last_run_at == ts


class TestLoopSeed(TestCase):
    """The ``0001_postgres_start`` migration seed lands one autonomous row per loop.

    The default-loops seed is a ``RunPython`` in ``0001_postgres_start`` (in its final
    per-loop-script / paused shape), so a fresh migrate lands exactly these rows.
    """

    def test_interval_loops_seeded_with_their_cadence(self) -> None:
        assert Loop.objects.get(name="inbox").delay_seconds == 60
        assert Loop.objects.get(name="followup").delay_seconds == 1800
        assert Loop.objects.get(name="arch_review").delay_seconds == 86400

    def test_orphan_slack_answer_row_is_not_seeded(self) -> None:
        # ``slack_answer`` has no registry MiniLoop, so the autonomous
        # fan-out can never run it — the seed never creates a ``slack_answer``
        # Loop row. It runs only via its dedicated ``loop-slack-answer`` ``/loop`` slot.
        assert not Loop.objects.filter(name="slack_answer").exists()

    def test_daily_loops_seeded_with_schedule(self) -> None:
        assert Loop.objects.get(name="news").daily_at == dt.time(8, 0)
        assert Loop.objects.get(name="dream").daily_at == dt.time(3, 0)
        assert Loop.objects.get(name="dogfood").delay_seconds == 86400

    def test_every_loop_is_its_own_autonomous_row(self) -> None:
        # The seeded set equals the canonical ``DEFAULT_LOOPS`` (== ``iter_loops()``);
        # the orphan ``slack_answer`` is never seeded (the one loop with no registry
        # MiniLoop). Derived, not hardcoded, so a newly-added default loop bumps this
        # automatically — pinned by
        # tests/teatree_loops/test_seed.py::test_seeded_loop_table_matches_iter_loops.
        # The migration seeds the baseline set; a loop added since lands through the install seed.
        seed_default_loops_and_prompts()
        assert Loop.objects.count() == len(DEFAULT_LOOPS)
        assert Loop.objects.filter(name="dispatch").exists()


class TestLoopBackfillSatisfiesXor(TestCase):
    """Every seeded row satisfies the FK prompt-XOR-script after the conversion."""

    def test_every_seeded_row_has_exactly_one_of_prompt_or_script(self) -> None:
        for loop in Loop.objects.all():
            assert (loop.prompt_id is not None) != bool(loop.script), loop.name

    def test_arch_review_prompt_text_migrated_to_a_prompt_row(self) -> None:
        loop = Loop.objects.get(name="arch_review")
        assert loop.prompt_id is not None
        assert loop.prompt.body != ""
        assert loop.script == ""

    def test_other_loops_run_their_own_per_loop_module(self) -> None:
        # Each script loop's ``script`` is its OWN module, never the
        # retired shared ``run.py``. The DB ``script`` column is per-loop and
        # load-bearing — the seed points every default script row at its own module.
        loop = Loop.objects.get(name="dispatch")
        assert loop.script == "src/teatree/loops/dispatch/loop.py"
        assert loop.prompt_id is None
        assert not Loop.objects.filter(script="src/teatree/loops/run.py").exists()


class TestWakeOfAnUnknownLoop(TestCase):
    def test_waking_an_unknown_loop_neither_invents_a_loop_nor_wakes_another(self) -> None:
        before = dict(Loop.objects.values_list("name", "woken_at"))

        assert Loop.objects.request_wake("demo-no-such-loop", timezone.now()) is None

        assert dict(Loop.objects.values_list("name", "woken_at")) == before


@pytest.mark.parametrize(
    ("delay_seconds", "words"),
    [
        (45, "every 45 seconds"),
        (60, "every minute"),
        (900, "every 15 minutes"),
        (3600, "every hour"),
        (5400, "every 90 minutes"),
        (7200, "every 2 hours"),
        (86400, "daily"),
        (172800, "every 2 days"),
        (604800, "weekly"),
    ],
)
def test_an_interval_loop_says_its_period_in_words(delay_seconds: int, words: str) -> None:
    assert Loop(name="probe", delay_seconds=delay_seconds).cadence_label == words


def test_a_scheduled_loop_says_its_time_and_a_tick_loop_says_so() -> None:
    assert Loop(name="probe", delay_seconds=86400, daily_at=dt.time(4, 0)).cadence_label == "daily 04:00"
    assert Loop(name="probe").cadence_label == "every tick"
