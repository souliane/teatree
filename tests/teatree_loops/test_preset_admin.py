"""Preset create/rename/delete/metadata — referrers move atomically or the write is refused."""

import pytest
from django.test import TestCase

from teatree.core.mode_resolution import DEFAULT_MODE_SETTING, resolve_active_mode
from teatree.core.models import ConfigSetting, Loop, Mode, ModeOverride, ModeSchedule, ModeScheduleSlot
from teatree.loops.preset_admin import create_preset, delete_preset, preset_referrers, rename_preset, update_preset_meta
from teatree.loops.preset_editing import PresetEditError


def _preset(name: str, **fields: object) -> Mode:
    preset, _ = Mode.objects.update_or_create(name=name, defaults={"entries": {}, **fields})
    return preset


class CreatePresetTestCase(TestCase):
    def test_create_persists_name_and_description(self) -> None:
        create_preset("night-shift", description="Nights only.")
        assert Mode.objects.by_name("night-shift").description == "Nights only."

    def test_create_starts_with_every_loop_off(self) -> None:
        """A newborn preset runs nothing — admitting a loop is always a deliberate edit."""
        create_preset("night-shift")

        entries = Mode.objects.by_name("night-shift").entries
        assert set(entries) == set(Loop.objects.values_list("name", flat=True))
        assert not any(entries.values())

    def test_duplicate_name_is_refused(self) -> None:
        create_preset("night-shift")
        with pytest.raises(PresetEditError):
            create_preset("night-shift")

    def test_non_slug_name_is_refused(self) -> None:
        with pytest.raises(PresetEditError):
            create_preset("night shift!")


class PresetMetadataTestCase(TestCase):
    def setUp(self) -> None:
        _preset("token-outage", description="stale text")

    def test_description_is_editable(self) -> None:
        update_preset_meta("token-outage", description="Token-budget guard.")
        assert Mode.objects.by_name("token-outage").description == "Token-budget guard."


class RenamePresetTestCase(TestCase):
    """A rename re-points every by-name referrer in one transaction — never orphans one."""

    def setUp(self) -> None:
        _preset("night-shift", description="Night shift.")
        _preset("present")
        self.schedule = ModeSchedule.objects.create(name="renametest")
        self.addCleanup(ModeOverride.objects.clear)

    def test_rename_moves_the_row(self) -> None:
        rename_preset("night-shift", "night-shifts")
        assert Mode.objects.by_name("night-shift") is None
        assert Mode.objects.by_name("night-shifts").description == "Night shift."

    def test_the_token_outage_preset_cannot_be_renamed_because_the_escape_names_it(self) -> None:
        _preset("token-outage")
        with pytest.raises(PresetEditError, match="token-outage escape"):
            rename_preset("token-outage", "token-outages")
        assert Mode.objects.by_name("token-outage") is not None

    def test_rename_repoints_schedule_slots(self) -> None:
        slot = ModeScheduleSlot.objects.create(
            schedule=self.schedule, days=[0], start_time="08:00", preset_name="night-shift"
        )
        rename_preset("night-shift", "night-shifts")
        assert ModeScheduleSlot.objects.get(pk=slot.pk).preset_name == "night-shifts"

    def test_rename_repoints_the_live_override(self) -> None:
        ModeOverride.objects.set_override("night-shift", reason="test override")
        rename_preset("night-shift", "night-shifts")
        assert ModeOverride.objects.current().preset_name == "night-shifts"
        assert resolve_active_mode().name == "night-shifts"

    def test_rename_repoints_the_default_mode_setting(self) -> None:
        ConfigSetting.objects.set_value(DEFAULT_MODE_SETTING, "present")
        self.addCleanup(ConfigSetting.objects.clear, DEFAULT_MODE_SETTING)
        rename_preset("present", "working")
        assert ConfigSetting.objects.get_effective(DEFAULT_MODE_SETTING) == "working"

    def test_rename_onto_an_existing_name_is_refused(self) -> None:
        with pytest.raises(PresetEditError):
            rename_preset("night-shift", "present")
        assert Mode.objects.by_name("night-shift") is not None

    def test_rename_to_a_non_slug_is_refused(self) -> None:
        with pytest.raises(PresetEditError):
            rename_preset("night-shift", "low tokens!")
        assert Mode.objects.by_name("night-shift") is not None

    def test_rename_of_an_unknown_preset_is_refused(self) -> None:
        with pytest.raises(PresetEditError):
            rename_preset("ghost", "spectre")


class DeletePresetTestCase(TestCase):
    def setUp(self) -> None:
        _preset("spare")
        _preset("present")
        self.schedule = ModeSchedule.objects.create(name="deletetest")
        self.addCleanup(ModeOverride.objects.clear)

    def test_unreferenced_preset_is_deleted(self) -> None:
        delete_preset("spare")
        assert Mode.objects.by_name("spare") is None

    def test_active_preset_is_refused(self) -> None:
        ModeOverride.objects.set_override("spare", reason="test override")
        with pytest.raises(PresetEditError, match="active"):
            delete_preset("spare")
        assert Mode.objects.by_name("spare") is not None

    def test_preset_used_by_a_schedule_slot_is_refused(self) -> None:
        ModeScheduleSlot.objects.create(schedule=self.schedule, days=[0], start_time="08:00", preset_name="spare")
        with pytest.raises(PresetEditError, match="deletetest"):
            delete_preset("spare")
        assert Mode.objects.by_name("spare") is not None

    def test_the_token_outage_preset_is_refused_because_the_escape_names_it(self) -> None:
        _preset("token-outage")
        with pytest.raises(PresetEditError, match="token-outage escape"):
            delete_preset("token-outage")
        assert Mode.objects.by_name("token-outage") is not None

    def test_referrers_are_reported_for_the_ui(self) -> None:
        ModeScheduleSlot.objects.create(schedule=self.schedule, days=[0], start_time="08:00", preset_name="spare")
        referrers = preset_referrers("spare")
        assert referrers.schedule_slots
        assert referrers.blocks_delete is True

    def test_unknown_preset_delete_is_refused(self) -> None:
        with pytest.raises(PresetEditError):
            delete_preset("ghost")
