"""A mask that keeps the box WRITING must leave something that can free the space.

The ONE structural rule left. It is pure over a total mask: every loop is named, so
nothing has to be resolved against a base column to judge it.
"""

import io

import django.test
import pytest
from django.core.management import call_command

from teatree.core.mode_resolution import DEFAULT_MODE_SETTING
from teatree.core.models import ConfigSetting, Mode, ModeOverride, ModeSchedule, ModeScheduleSlot
from teatree.core.models.mode_shape import BACKUP_LOOP, DISK_RECLAIM_LOOPS, backup_without_reclaim
from teatree.loop.preset_resolution import ACTIVE_SCHEDULE_SETTING
from teatree.loops.preset_editing import PresetEditError
from teatree.loops.preset_seed import seed_default_presets_and_schedules
from teatree.loops.schedule_editing import active_schedule_name, set_active_schedule, upsert_schedule_slot
from teatree.loops.seed import seed_default_loops_and_prompts


def _mask(**overrides: bool) -> dict[str, bool]:
    base = {BACKUP_LOOP: False, **dict.fromkeys(DISK_RECLAIM_LOOPS, True)}
    return {**base, **overrides}


class TestBackupWithoutReclaim:
    def test_a_writer_with_the_reclaim_loop_quiet_is_named(self) -> None:
        found = backup_without_reclaim(_mask(db_backup=True, resource_pressure=False))

        assert found is not None
        assert found.quieted_reclaim == DISK_RECLAIM_LOOPS
        assert BACKUP_LOOP in found.detail
        assert "t3 loop preset edit <mode> --set resource_pressure=on" in found.detail

    def test_a_writer_with_the_reclaim_loop_running_is_not_the_shape(self) -> None:
        assert backup_without_reclaim(_mask(db_backup=True)) is None

    def test_a_quiet_writer_is_never_the_shape(self) -> None:
        assert backup_without_reclaim(_mask(resource_pressure=False)) is None

    def test_a_mask_naming_nothing_is_never_the_shape(self) -> None:
        assert backup_without_reclaim({}) is None

    def test_the_all_off_off_preset_passes(self) -> None:
        assert backup_without_reclaim(dict.fromkeys((BACKUP_LOOP, *DISK_RECLAIM_LOOPS), False)) is None


class TestASwitchNeverPutsAConsumingMaskInForce(django.test.TestCase):
    """`preset use`, `preset auto`, a schedule switch and a slot edit refuse a mask that only consumes disk."""

    def setUp(self) -> None:
        seed_default_loops_and_prompts()
        seed_default_presets_and_schedules()
        consuming = {**Mode.objects.get(name="present").entries, "resource_pressure": False}
        Mode.objects.create(name="consuming", entries=consuming)

    def _run(self, *arguments: str) -> str:
        output = io.StringIO()
        with pytest.raises(SystemExit):
            call_command(*arguments, stdout=output, stderr=output)
        return output.getvalue()

    def test_preset_use_is_refused_in_plain_words(self) -> None:
        message = self._run("loop_preset", "use", "consuming", "--reason", "test")

        assert "Switching to preset consuming refused" in message
        assert not ModeOverride.objects.exists()

    def test_auto_is_refused_while_the_schedule_would_put_one_in_force(self) -> None:
        ModeOverride.objects.set_override("present", reason="test")
        ModeScheduleSlot.objects.filter(schedule__name="standard").update(preset_name="consuming")

        message = self._run("loop_preset", "auto")

        assert "Handing control back to the schedule refused" in message
        assert ModeOverride.objects.exists()

    def test_a_schedule_switch_and_a_slot_edit_are_refused(self) -> None:
        schedule = ModeSchedule.objects.get(name="always-afk")
        ModeScheduleSlot.objects.filter(schedule=schedule).update(preset_name="consuming")

        with pytest.raises(PresetEditError, match="Activating schedule always-afk refused"):
            set_active_schedule("always-afk")
        with pytest.raises(PresetEditError, match="A slot of standard refused"):
            upsert_schedule_slot("standard", days=[0], start_time="06:00", preset_name="consuming")

    def test_the_public_schedule_command_refuses_and_keeps_the_pin(self) -> None:
        ModeScheduleSlot.objects.filter(schedule__name="always-afk").update(preset_name="consuming")
        before = active_schedule_name()

        message = self._run("loop_schedule", "set-active", "always-afk")

        assert "Activating schedule always-afk refused" in message
        assert active_schedule_name() == before

    def test_clearing_the_calendar_or_its_only_slot_is_refused_when_the_default_only_consumes(self) -> None:
        ConfigSetting.objects.set_value(ACTIVE_SCHEDULE_SETTING, "always-afk")
        ConfigSetting.objects.set_value(DEFAULT_MODE_SETTING, "consuming")

        message = self._run("loop_schedule", "clear-active")

        assert "Clearing the active schedule refused" in message
        assert active_schedule_name() == "always-afk"
        (only,) = ModeScheduleSlot.objects.filter(schedule__name="always-afk")
        message = self._run("loop_schedule", "delete-slot", "always-afk", str(only.pk))
        assert "Removing a slot of always-afk refused" in message
        assert ModeScheduleSlot.objects.filter(pk=only.pk).exists()

    def test_activating_a_calendar_with_no_slots_is_refused_when_the_default_only_consumes(self) -> None:
        ConfigSetting.objects.set_value(DEFAULT_MODE_SETTING, "consuming")
        ModeScheduleSlot.objects.filter(schedule__name="always-afk").delete()
        before = active_schedule_name()

        message = self._run("loop_schedule", "set-active", "always-afk")

        assert "Activating schedule always-afk refused" in message
        assert active_schedule_name() == before

    def test_clearing_is_allowed_when_the_default_is_safe(self) -> None:
        call_command("loop_schedule", "clear-active", stdout=io.StringIO())

        assert active_schedule_name() == ""
