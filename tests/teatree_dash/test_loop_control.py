"""Loop-control read model: effective verdict + deciding layer, and the action dispatch."""

import datetime as dt
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from teatree.core.loop_lease_manager import INFRA_SLOTS
from teatree.core.models import ConfigSetting, Mode, ModeOverride, ModeSchedule, ModeScheduleSlot
from teatree.core.models.loop import Loop
from teatree.core.models.loop_lease import LoopLease
from teatree.core.models.loop_state import LoopState
from teatree.dash import loop_control
from teatree.loop.preset_resolution import ACTIVE_SCHEDULE_SETTING
from teatree.loops.enable_verdict import LoopVerdict
from teatree.loops.loop_table import loop_block_reasons
from teatree.loops.registry import iter_loops


def _make_loop(name: str = "dashloop") -> Loop:
    return Loop.objects.create(name=name, script="teatree.loops.review", delay_seconds=60)


class LoopRowsTestCase(TestCase):
    def test_an_un_overridden_loop_is_decided_by_the_preset(self) -> None:
        _make_loop()
        row = next(r for r in loop_control.build_loop_rows() if r.name == "dashloop")
        assert row.effective is True
        assert row.deciding_layer == "preset (default)"

    def test_paused_loop_held_at_l4(self) -> None:
        _make_loop()
        LoopState.objects.pause("dashloop")
        row = next(r for r in loop_control.build_loop_rows() if r.name == "dashloop")
        assert row.effective is False
        assert "paused" in row.deciding_layer

    def test_a_manual_override_decides_and_names_its_reason(self) -> None:
        _make_loop()
        Loop.objects.set_manual_override("dashloop", runs=False, reason="incident 42")
        row = next(r for r in loop_control.build_loop_rows() if r.name == "dashloop")
        assert row.effective is False
        assert row.deciding_layer == "manual override — incident 42"


class LoopRowTagsTestCase(TestCase):
    """The row's tags come from the ``MiniLoop`` declaration, never from the DB row."""

    def test_registered_loop_carries_its_declared_tags(self) -> None:
        row = next(r for r in loop_control.build_loop_rows() if r.name == "review")
        assert row.tags == ("ingress", "egress", "colleague", "ai")

    def test_local_only_loop_carries_determinism_alone(self) -> None:
        row = next(r for r in loop_control.build_loop_rows() if r.name == "db_backup")
        assert row.tags == ("deterministic",)

    def test_row_with_no_registered_loop_carries_no_tags(self) -> None:
        _make_loop("dash-unregistered")
        row = next(r for r in loop_control.build_loop_rows() if r.name == "dash-unregistered")
        assert row.tags == ()


class LoopRowsPresetMaskTestCase(TestCase):
    """The dashboard verdict honours the preset mask, not just enabled+held."""

    def _activate(self, preset_name: str, entries: dict[str, bool]) -> None:
        Mode.objects.create(name=preset_name, entries=entries)
        ModeOverride.objects.set_override(preset_name, reason="test override")

    def test_preset_masked_off_loop_is_not_effective(self) -> None:
        _make_loop()
        self._activate("dash-away", {"dashloop": False})
        row = next(r for r in loop_control.build_loop_rows() if r.name == "dashloop")
        assert row.effective is False
        assert row.deciding_layer == "preset (pinned)"

    def test_a_preset_admitted_loop_is_effective(self) -> None:
        _make_loop()
        self._activate("dash-present", {"dashloop": True})
        row = next(r for r in loop_control.build_loop_rows() if r.name == "dashloop")
        assert row.effective is True
        assert row.deciding_layer == "preset (pinned)"

    def test_hold_still_wins_over_a_force_on_preset(self) -> None:
        _make_loop()
        LoopState.objects.pause("dashloop")
        self._activate("dash-present", {"dashloop": True})
        row = next(r for r in loop_control.build_loop_rows() if r.name == "dashloop")
        assert row.effective is False
        assert "paused" in row.deciding_layer

    def test_disabled_via_loopstate_reads_a_hold(self) -> None:
        _make_loop()
        LoopState.objects.disable("dashloop")
        row = next(r for r in loop_control.build_loop_rows() if r.name == "dashloop")
        assert row.effective is False
        assert row.deciding_layer == "hold — disabled"

    @override_settings(USE_TZ=True, TIME_ZONE="UTC")
    def test_active_schedule_slot_decides_at_l2(self) -> None:
        _make_loop()
        Mode.objects.create(name="dash-away", entries={"dashloop": False})
        schedule = ModeSchedule.objects.create(name="standard", timezone="UTC")
        # An all-day, every-weekday slot always governs "now".
        ModeScheduleSlot.objects.create(
            schedule=schedule, days=[0, 1, 2, 3, 4, 5, 6], start_time=dt.time(0, 0), preset_name="dash-away"
        )
        ConfigSetting.objects.set_value(ACTIVE_SCHEDULE_SETTING, "standard")
        row = next(r for r in loop_control.build_loop_rows() if r.name == "dashloop")
        assert row.effective is False
        assert row.deciding_layer == "preset (schedule)"


class LoopRowsRaceSafetyTestCase(TestCase):
    """A verdict whose ``Loop`` row vanished between the two reads is skipped, not a KeyError."""

    def test_verdict_without_a_loop_row_is_skipped(self) -> None:
        _make_loop("dash-present")
        phantom = LoopVerdict(name="ghost-loop", admitted=True, layer="base", detail="Loop.enabled")
        real = LoopVerdict(name="dash-present", admitted=True, layer="base", detail="Loop.enabled")
        with patch("teatree.dash.loop_control.effective_verdicts", return_value=[phantom, real]):
            names = {row.name for row in loop_control.build_loop_rows()}
        assert names == {"dash-present"}


class BuildLoopControlTestCase(TestCase):
    def test_view_carries_rows_and_header_state(self) -> None:
        _make_loop()
        # The switcher renders one button per Mode row, so the header needs real rows.
        Mode.objects.all().delete()
        Mode.objects.create(name="present", entries={})
        view = loop_control.build_loop_control()
        assert any(r.name == "dashloop" for r in view.loops)
        assert view.mode.mode_name
        assert view.mode.mode_names == ("present",)

    def test_a_held_lease_row_of_a_retired_slot_is_never_shown_beside_the_live_infra_slots(self) -> None:
        now = dt.datetime.now(dt.UTC)
        for name in ("loop-retired-scan", "loop:retired-scan", INFRA_SLOTS[0]):
            LoopLease.objects.create(
                name=name,
                owner="gone-session",
                acquired_at=now,
                last_acquired_at=now,
                lease_expires_at=now + dt.timedelta(minutes=5),
            )

        shown = [slot.name for slot in loop_control.build_loop_control().infra_slots]

        assert shown == list(INFRA_SLOTS)


class TheLoopRowStatesWhyTheTickWouldNotRunItTestCase(TestCase):
    """The one loop component carries the tick's own refusal reason and the starved flag."""

    @staticmethod
    def _registered_loop() -> str:
        name = iter_loops()[0].name
        Loop.objects.filter(name=name).delete()
        Loop.objects.create(name=name, script=f"{name}/run.py", delay_seconds=60, enabled=True, last_run_at=None)
        return name

    def test_every_reason_is_the_admission_gates_own_string(self) -> None:
        self._registered_loop()
        reasons = loop_block_reasons(timezone.now())
        for row in loop_control.build_loop_rows():
            assert row.blocked_reason == reasons.get(row.name, "")

    def test_a_due_enabled_loop_states_no_refusal(self) -> None:
        name = self._registered_loop()
        row = next(row for row in loop_control.build_loop_rows() if row.name == name)
        assert row.blocked_reason == ""

    def test_a_driverless_admitted_loop_is_starved_and_still_admitted(self) -> None:
        name = self._registered_loop()
        with patch("teatree.dash.loop_control.starved_loop_names", return_value={name}):
            row = next(row for row in loop_control.build_loop_rows() if row.name == name)
        assert row.starved
        assert row.blocked_reason == ""

    def test_a_driven_admitted_loop_is_not_starved(self) -> None:
        name = self._registered_loop()
        with patch("teatree.dash.loop_control.starved_loop_names", return_value=set()):
            row = next(row for row in loop_control.build_loop_rows() if row.name == name)
        assert not row.starved
