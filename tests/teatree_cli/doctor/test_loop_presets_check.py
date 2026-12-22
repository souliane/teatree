"""``_check_loop_presets`` — the `t3 doctor` dangling-reference warning."""

import datetime as dt
import io
from contextlib import redirect_stdout
from unittest.mock import patch

import django.test

from teatree.cli.doctor.checks_loop import _check_loop_presets
from teatree.core.models import ConfigSetting, Loop, Mode, ModeOverride, ModeSchedule, ModeScheduleSlot
from teatree.loop.preset_resolution import ACTIVE_SCHEDULE_SETTING
from teatree.loops.preset_seed import seed_default_presets_and_schedules
from teatree.loops.seed import seed_default_loops_and_prompts


@django.test.override_settings(USE_TZ=True, TIME_ZONE="UTC")
class TestLoopPresetsDoctorCheck(django.test.TestCase):
    def test_clean_tables_pass(self) -> None:
        assert _check_loop_presets() is True

    def test_override_naming_deleted_preset_warns(self) -> None:
        ModeOverride.objects.set_override("ghost", reason="test override")
        assert _check_loop_presets() is False

    def test_slot_naming_deleted_preset_warns(self) -> None:
        schedule = ModeSchedule.objects.create(name="standard", timezone="UTC")
        ModeScheduleSlot.objects.create(schedule=schedule, days=[0], start_time=dt.time(8, 0), preset_name="ghost")
        assert _check_loop_presets() is False

    def test_entry_naming_deleted_loop_warns(self) -> None:
        Mode.objects.create(name="p", entries={"nonexistent_loop": False})
        assert _check_loop_presets() is False

    def test_an_entry_naming_a_removed_loop_whose_row_waits_for_its_drop_step_passes(self) -> None:
        Mode.objects.create(name="p", entries={"dm_sweep": True, "idle_stack_reaper": False})
        assert _check_loop_presets() is True

    def test_known_references_pass(self) -> None:
        Loop.objects.create(name="kr-review", delay_seconds=60, script="src/teatree/loops/kr-review/loop.py")
        Mode.objects.create(name="maintenance", entries={"kr-review": False})
        ModeOverride.objects.set_override("maintenance", reason="test override")
        assert _check_loop_presets() is True

    def test_active_schedule_naming_unknown_warns(self) -> None:
        ConfigSetting.objects.set_value(ACTIVE_SCHEDULE_SETTING, "ghost")
        assert _check_loop_presets() is False

    def test_a_check_that_cannot_read_is_a_failure(self) -> None:
        buf = io.StringIO()
        with (
            patch("teatree.cli.doctor.checks_loop.consistency_findings", side_effect=RuntimeError("db offline")),
            redirect_stdout(buf),
        ):
            assert _check_loop_presets() is False
        out = buf.getvalue()
        assert "FAIL" in out
        assert "RuntimeError" in out


class TestApplyShippedSwitchOnWarning(django.test.TestCase):
    def setUp(self) -> None:
        seed_default_loops_and_prompts()
        seed_default_presets_and_schedules()

    def _check_output(self) -> str:
        buf = io.StringIO()
        with redirect_stdout(buf):
            assert _check_loop_presets() is True
        return buf.getvalue()

    def test_presets_stored_as_shipped_are_quiet(self) -> None:
        assert self._check_output() == ""

    def test_a_loop_stored_off_that_ships_on_is_named_and_the_check_still_passes(self) -> None:
        Mode.objects.filter(name="present").update(
            entries=Mode.objects.get(name="present").entries | {"backlog_sweep": False, "news": False}
        )

        out = self._check_output()

        assert out.count("WARN") == 1
        assert "WARN  Loop preset present: `t3 loop preset apply-shipped` would switch on backlog_sweep, news" in out
        assert "--dry-run" in out

    def test_a_crashed_switch_on_read_warns_and_the_check_still_passes(self) -> None:
        with patch(
            "teatree.loops.preset_shipped_apply.loops_apply_shipped_switches_on",
            side_effect=RuntimeError("db offline"),
        ):
            out = self._check_output()

        assert "WARN" in out
        assert "RuntimeError" in out
