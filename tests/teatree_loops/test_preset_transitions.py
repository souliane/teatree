"""teatree.loops.preset_transitions — the side-effect-only transition chain.

The chain never affects resolution (that is read-time); it posts one Slack line per switch
and tells the owner which loops differ from the preset. Notify is patched at the boundary.
"""

import datetime as dt
from unittest.mock import patch

import django.test
from django.utils import timezone

from teatree.core.mode_resolution import DEFAULT_MODE_SETTING
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import ConfigSetting, Loop, Mode, ModeOverride, ModeSchedule, ModeScheduleSlot
from teatree.core.owner_dm import admin_post_contract
from teatree.core.owner_dm.admin_post_contract import AdminMessage
from teatree.loops.preset_transitions import apply_preset_transition
from teatree.types import AdminCardKind

_STAMP_KEY = "loop_preset_transition_stamp"
_ENSURE_TIMERS = "teatree.loops.timer_reconciler.ensure_loop_timers"
_FACTORY = "https://factory.example.test"


def _differing(preset: str, *lines: str) -> str:
    head = f"Loop preset → {preset}. Loops that differ from the preset (see the <{_FACTORY}/dash/loops/|loops page>):"
    return "\n".join((head, *lines))


@django.test.override_settings(USE_TZ=True, TIME_ZONE="UTC")
class TestApplyPresetTransition(django.test.TestCase):
    def _activate(self, preset_name: str, **kwargs: object) -> None:
        Mode.objects.get_or_create(name=preset_name, defaults={"entries": {}, **kwargs})
        ModeOverride.objects.set_override(preset_name, reason="test override")

    def test_no_active_preset_is_unchanged(self) -> None:
        with patch("teatree.loops.preset_transitions.notify_user"):
            outcome = apply_preset_transition(timezone.now())
        assert outcome["unchanged"] == 1
        assert ConfigSetting.objects.get_effective(_STAMP_KEY) is None

    def test_switch_stamps_the_new_mode(self) -> None:
        self._activate("away")
        with patch("teatree.loops.preset_transitions.notify_user"):
            outcome = apply_preset_transition(timezone.now())
        assert outcome["switched"] == "away"
        assert ConfigSetting.objects.get_effective(_STAMP_KEY) == "away"

    def test_second_pass_same_mode_is_unchanged(self) -> None:
        self._activate("away")
        with patch("teatree.loops.preset_transitions.notify_user"):
            apply_preset_transition(timezone.now())
            outcome = apply_preset_transition(timezone.now())
        assert outcome["unchanged"] == 1

    def test_a_standing_override_survives_the_pass(self) -> None:
        """A7: nothing reaps an override on a timer — only a person clears one."""
        Mode.objects.update_or_create(name="off", defaults={"entries": {}})
        ModeOverride.objects.set_override(
            "off", reason="holiday hold", expected_lift_at=timezone.now() - dt.timedelta(hours=1)
        )
        with patch("teatree.loops.preset_transitions.notify_user"):
            apply_preset_transition(timezone.now())
        assert ModeOverride.objects.count() == 1

    def test_switch_posts_one_slack_line(self) -> None:
        self._activate("away")
        with patch("teatree.loops.preset_transitions.notify_user") as notify:
            apply_preset_transition(timezone.now())
        notify.assert_called_once()


@django.test.override_settings(USE_TZ=True, TIME_ZONE="UTC")
class TestTransitionReconcilesTheChains(django.test.TestCase):
    """A switch re-heads the chains it just changed membership of.

    Chain membership is the preset verdict, so a switch that forces a loop ON leaves it
    driverless — and one that masks a loop OFF leaves a chain to prune — until something
    reconciles. The 5-minute reconcile chain would eventually, but this 60s chain is the
    switch's own chokepoint, so the new membership takes effect at the switch.
    """

    def test_a_switch_reconciles_the_timer_chains(self) -> None:
        Mode.objects.update_or_create(name="away", defaults={"entries": {}})
        ModeOverride.objects.set_override("away", reason="test override")
        with (
            patch("teatree.loops.preset_transitions.notify_user"),
            patch(_ENSURE_TIMERS) as ensure,
        ):
            apply_preset_transition(timezone.now())
        ensure.assert_called_once()

    def test_an_unchanged_pass_does_not_reconcile(self) -> None:
        # The FIRST pass always reconciles: an unstamped box has no recorded mode, and a
        # worker that just started must not assume the chains match whatever governs now.
        # Idempotence is the claim about the SECOND pass.
        with patch("teatree.loops.preset_transitions.notify_user"):
            apply_preset_transition(timezone.now())
            with patch(_ENSURE_TIMERS) as ensure:
                apply_preset_transition(timezone.now())
        ensure.assert_not_called()

    def test_an_l0_default_mode_change_reconciles(self) -> None:
        # The chokepoint was DEAD for this whole class of change: the preset layer returns
        # the same ``None`` before and after an L0 ``default_mode`` flip, so a stamp keyed
        # on it never fired while the mask — and therefore chain membership — moved.
        Mode.objects.update_or_create(name="l0-target", defaults={"entries": {}})
        with patch("teatree.loops.preset_transitions.notify_user"):
            apply_preset_transition(timezone.now())
            ConfigSetting.objects.set_value(DEFAULT_MODE_SETTING, "l0-target")
            with patch(_ENSURE_TIMERS) as ensure:
                outcome = apply_preset_transition(timezone.now())
        ensure.assert_called_once()
        assert outcome["reconciled"] == "l0-target"

    def test_an_l0_change_does_not_post_a_switch_line(self) -> None:
        # The two stamps are separate on purpose: the Slack line is about the OWNER's
        # own switch, so a mode change the owner never made must not post.
        Mode.objects.update_or_create(name="l0-quiet", defaults={"entries": {}})
        with patch("teatree.loops.preset_transitions.notify_user") as notify:
            apply_preset_transition(timezone.now())
            ConfigSetting.objects.set_value(DEFAULT_MODE_SETTING, "l0-quiet")
            notify.reset_mock()
            apply_preset_transition(timezone.now())
        notify.assert_not_called()

    def test_a_reconcile_failure_never_breaks_the_transition(self) -> None:
        Mode.objects.update_or_create(name="away", defaults={"entries": {}})
        ModeOverride.objects.set_override("away", reason="test override")
        with (
            patch("teatree.loops.preset_transitions.notify_user"),
            patch(_ENSURE_TIMERS, side_effect=RuntimeError("db down")),
        ):
            outcome = apply_preset_transition(timezone.now())
        assert outcome["switched"] == "away"


@django.test.override_settings(USE_TZ=True, TIME_ZONE="UTC", CSRF_TRUSTED_ORIGINS=[_FACTORY])
class TestTheLoopsOffThePresetMessage(django.test.TestCase):
    """At a preset switch the owner is told which loops are on or off differently from what it says."""

    NOW = dt.datetime(2026, 11, 2, 10, tzinfo=dt.UTC)  # a Monday

    def setUp(self) -> None:
        for name in ("aaa", "bbb", "ccc"):
            Loop.objects.create(name=name, script=f"loops/{name}.py", delay_seconds=60)
        Mode.objects.update_or_create(name="present", defaults={"entries": {"aaa": True, "bbb": True, "ccc": False}})
        Mode.objects.update_or_create(name="off", defaults={"entries": {"aaa": False, "bbb": False, "ccc": False}})
        patcher = patch("teatree.loops.preset_transitions.notify_user")
        self.notify = patcher.start()
        self.addCleanup(patcher.stop)
        apply_preset_transition(self.NOW)  # the first pass stamps a box that has never been stamped
        self.notify.reset_mock()

    def owner_messages(self) -> list[str]:
        return [
            call.args[0]
            for call in self.notify.call_args_list
            if call.kwargs["audience"] == NotifyAudience.ADMIN_ESCALATION
            and not call.kwargs["idempotency_key"].startswith(AdminCardKind.PRESET_CHANGE)
        ]

    def test_it_lists_the_loops_that_differ_with_both_states(self) -> None:
        Loop.objects.set_manual_override("aaa", runs=True, reason="trial")
        Loop.objects.set_manual_override("ccc", runs=True, reason="trial")
        ModeOverride.objects.set_override("off", reason="holiday")
        outcome = apply_preset_transition(self.NOW + dt.timedelta(minutes=1))
        expected = _differing("off", "- aaa: on now, the preset says off.", "- ccc: on now, the preset says off.")
        assert self.owner_messages() == [expected]
        assert outcome["differs_from_preset"] == 2

    def test_a_loop_named_after_work_items_is_listed_in_a_message_the_admin_rules_let_through(self) -> None:
        """Mutant: send the list with no link and a loop named after issues gets the whole message refused."""
        Loop.objects.update_or_create(name="issue_implementer", defaults={"script": "loops/issue_implementer.py"})
        Loop.objects.set_manual_override("issue_implementer", runs=True, reason="trial")
        ModeOverride.objects.set_override("off", reason="holiday")

        apply_preset_transition(self.NOW + dt.timedelta(minutes=1))

        [text] = self.owner_messages()
        assert admin_post_contract.problems(AdminMessage(channel="D-OWNER", text=text)) == []
        assert text == _differing("off", "- issue implementer: on now, the preset says off.")

    def test_a_loop_forced_off_against_a_preset_that_says_on_is_listed(self) -> None:
        Loop.objects.set_manual_override("aaa", runs=False, reason="noisy")
        ModeOverride.objects.set_override("present", reason="back at the desk")
        apply_preset_transition(self.NOW + dt.timedelta(minutes=1))
        assert self.owner_messages() == [_differing("present", "- aaa: off now, the preset says on.")]

    def test_an_override_that_agrees_with_the_preset_is_not_listed_and_nothing_is_sent(self) -> None:
        Loop.objects.set_manual_override("aaa", runs=True, reason="trial")
        ModeOverride.objects.set_override("present", reason="back at the desk")
        outcome = apply_preset_transition(self.NOW + dt.timedelta(minutes=1))
        assert outcome["switched"] == "present"
        assert outcome["differs_from_preset"] == 0
        assert self.owner_messages() == []

    def test_a_held_loop_counts_because_it_is_off_whatever_the_preset_says(self) -> None:
        Loop.objects.hold("aaa")
        ModeOverride.objects.set_override("present", reason="back at the desk")
        apply_preset_transition(self.NOW + dt.timedelta(minutes=1))
        assert self.owner_messages() == [_differing("present", "- aaa: off now, the preset says on.")]

    def test_a_schedule_slot_is_a_route(self) -> None:
        Loop.objects.set_manual_override("aaa", runs=True, reason="trial")
        schedule = ModeSchedule.objects.create(name="normal", timezone="UTC")
        ModeScheduleSlot.objects.create(schedule=schedule, days=[0], start_time=dt.time(0), preset_name="present")
        ModeScheduleSlot.objects.create(schedule=schedule, days=[0], start_time=dt.time(10, 1), preset_name="off")
        ConfigSetting.objects.set_value("active_loop_schedule", "normal")
        apply_preset_transition(self.NOW)  # the schedule takes over with its 00:00 slot
        self.notify.reset_mock()
        apply_preset_transition(self.NOW)
        assert self.owner_messages() == []
        apply_preset_transition(self.NOW + dt.timedelta(minutes=1))  # the 10:01 slot starts
        assert self.owner_messages() == [_differing("off", "- aaa: on now, the preset says off.")]

    def test_a_default_mode_change_is_a_route(self) -> None:
        Loop.objects.set_manual_override("ccc", runs=True, reason="trial")
        ConfigSetting.objects.set_value(DEFAULT_MODE_SETTING, "off")
        apply_preset_transition(self.NOW + dt.timedelta(minutes=1))
        assert self.owner_messages() == [_differing("off", "- ccc: on now, the preset says off.")]

    def test_a_pass_with_no_switch_sends_nothing(self) -> None:
        Loop.objects.set_manual_override("aaa", runs=False, reason="noisy")
        apply_preset_transition(self.NOW + dt.timedelta(minutes=1))
        assert self.owner_messages() == []

    def test_a_default_mode_change_with_no_differing_loop_sends_nothing(self) -> None:
        ConfigSetting.objects.set_value(DEFAULT_MODE_SETTING, "off")
        outcome = apply_preset_transition(self.NOW + dt.timedelta(minutes=1))
        assert outcome["reconciled"] == "off"
        assert outcome["differs_from_preset"] == 0
        assert self.owner_messages() == []

    def test_it_goes_to_the_owner_under_a_key_that_is_stable_within_the_minute(self) -> None:
        Loop.objects.set_manual_override("aaa", runs=True, reason="trial")
        ModeOverride.objects.set_override("off", reason="holiday")
        at = self.NOW + dt.timedelta(minutes=1)
        apply_preset_transition(at)
        message = next(
            call for call in self.notify.call_args_list if call.kwargs["audience"] == NotifyAudience.ADMIN_ESCALATION
        )
        assert message.kwargs["idempotency_key"] == "loop_override_standing:off:202611021001"

    def test_a_failing_send_never_breaks_the_pass(self) -> None:
        self.notify.side_effect = RuntimeError("slack down")
        Loop.objects.set_manual_override("aaa", runs=True, reason="trial")
        ModeOverride.objects.set_override("off", reason="holiday")
        outcome = apply_preset_transition(self.NOW + dt.timedelta(minutes=1))
        assert outcome["switched"] == "off"
        assert outcome["differs_from_preset"] == 0
        assert ConfigSetting.objects.get_effective(_STAMP_KEY) == "off"
