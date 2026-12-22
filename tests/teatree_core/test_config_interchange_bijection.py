# test-path: cross-cutting
"""Export and import are inverses over everything the dashboard carries: settings, loops, cadences, presets.

The dashboard's export is the one surface the owner reads, so the properties are asserted through it
(:mod:`teatree.dash.interchange`), on a box whose loops, presets and schedule are all tuned:

*   **the file shows the tuning** — the defaults shape and the full-with-defaults shape are built from the
    live rows, so a retuned cadence, loop state or colleague action is in the file instead of the shipped
    value that used to be copied over it;
*   **export, import, export is the identity** — on the same box (a no-op) and on a box that lost the tuning
    (a restore), for each of the three shapes;
*   **the matrix is understood** — ``[loop_presets]`` imports onto each mode's ``entries``;
*   **an import never removes a value** — a value equal to the default leaves an override in place.
"""

import datetime as dt
import tomllib

from django.test import TestCase

from teatree.config.cold_defaults import DEFAULTS_TOML, flatten_settings_table
from teatree.core.config_interchange.migration import export_db_to_toml, import_toml_to_db
from teatree.core.models import ConfigSetting, Loop, Mode, ModeSchedule
from teatree.dash.interchange import export_text, import_preview
from teatree.loops.preset_seed import seed_default_presets_and_schedules
from teatree.loops.seed import seed_default_loops_and_prompts
from tests._untouched_box import seed_an_untouched_box

_SHIPPED_TEXT = DEFAULTS_TOML.read_text(encoding="utf-8")
_AFK_ACTIONS = ["own_mr_replies", "ticket_note"]

_SHAPES = {
    "plain": {},
    "full with defaults": {"include_defaults": True},
    "defaults shape": {"default_keys_only": True, "include_defaults": True},
}


def _seed() -> None:
    seed_default_loops_and_prompts()
    seed_default_presets_and_schedules()


def _tune_every_family() -> None:
    maintenance = Mode.objects.get(name="maintenance")
    Loop.objects.filter(name="inbox").update(delay_seconds=90)
    Loop.objects.filter(name="followup").update(colleague_facing=False)
    Loop.objects.filter(name="arch_review").update(daily_at=dt.time(5, 30))
    Mode.objects.filter(name="maintenance").update(entries={**maintenance.entries, "news": True})
    Mode.objects.filter(name="afk").update(allowed_actions=_AFK_ACTIONS)
    ModeSchedule.objects.filter(name="standard").update(timezone="UTC")
    ConfigSetting.objects.set_value("provision_max_concurrency", 4)
    ConfigSetting.objects.set_value("dream_umbrella_url", "scoped", scope="demo")


def _seed_state() -> dict[str, object]:
    return {
        "loops": {
            row.name: (row.delay_seconds, row.daily_at, row.colleague_facing, row.description)
            for row in Loop.objects.all()
        },
        "modes": {row.name: (row.description, row.entries, row.allowed_actions) for row in Mode.objects.all()},
        "schedules": {row.name: (row.description, row.timezone) for row in ModeSchedule.objects.all()},
    }


def _lose_the_tuning() -> None:
    ConfigSetting.objects.all().delete()
    ModeSchedule.objects.all().delete()
    Mode.objects.all().delete()
    Loop.objects.all().delete()
    _seed()


class TestTheExportShowsEveryTuning(TestCase):
    def setUp(self) -> None:
        _seed()
        _tune_every_family()

    def _assert_tuning_is_in(self, document: dict[str, object]) -> None:
        assert document["loops"]["inbox"]["delay_seconds"] == 90
        assert document["loops"]["followup"]["colleague_facing"] is False
        assert document["loops"]["arch_review"]["daily_at"] == dt.time(5, 30)
        assert document["loop_presets"]["news"]["maintenance"] is True
        assert document["modes"]["afk"]["allowed_actions"] == _AFK_ACTIONS
        assert document["schedules"]["standard"]["timezone"] == "UTC"
        assert flatten_settings_table(document["teatree"])["provision_max_concurrency"] == 4

    def test_the_defaults_shape_carries_the_live_loops_presets_and_schedule(self) -> None:
        self._assert_tuning_is_in(tomllib.loads(export_text(default_keys_only=True, include_defaults=True)))

    def test_the_full_export_with_defaults_carries_the_same_tuning_and_the_overlay_scope(self) -> None:
        document = tomllib.loads(export_text(include_defaults=True))
        self._assert_tuning_is_in(document)
        assert document["overlays"]["demo"] == {"dream_umbrella_url": "scoped"}

    def test_an_entry_the_file_does_not_ship_is_reported_rather_than_dropped_in_silence(self) -> None:
        Loop.objects.create(name="home-grown", delay_seconds=60, script="loops/home_grown.py")
        result = export_db_to_toml(default_keys_only=True, include_defaults=True)
        assert [(row.scope, row.key) for row in result.omitted] == [("", "loops.home-grown")]
        assert "home-grown" not in result.toml


class TestTheInstallPinsTheCalendarAndTheExportSaysSo(TestCase):
    def test_a_seeded_box_exports_the_pinned_calendar_and_imports_it_as_no_change(self) -> None:
        _seed()
        exported = export_text(default_keys_only=True, include_defaults=True)
        assert flatten_settings_table(tomllib.loads(exported)["teatree"])["active_loop_schedule"] == "standard"
        assert import_preview(exported).written == ()


class TestAnUntunedBoxExportsTheShippedFile(TestCase):
    def setUp(self) -> None:
        seed_an_untouched_box()

    def test_the_defaults_shape_is_the_shipped_file_byte_for_byte(self) -> None:
        assert export_text(default_keys_only=True, include_defaults=True) == _SHIPPED_TEXT

    def test_the_full_export_with_defaults_says_the_same_as_the_shipped_file(self) -> None:
        assert tomllib.loads(export_text(include_defaults=True)) == tomllib.loads(_SHIPPED_TEXT)


class TestExportImportExportIsTheIdentity(TestCase):
    def setUp(self) -> None:
        _seed()
        _tune_every_family()

    def test_importing_a_box_its_own_export_changes_nothing_in_every_shape(self) -> None:
        for shape, flags in _SHAPES.items():
            with self.subTest(shape):
                result = import_preview(export_text(**flags))
                assert result.rejected == ()
                assert result.written == ()

    def test_a_box_that_lost_the_tuning_gets_it_back_from_the_file_in_every_shape(self) -> None:
        for shape, flags in _SHAPES.items():
            with self.subTest(shape):
                _lose_the_tuning()
                _tune_every_family()
                tuned = _seed_state()
                exported = export_text(**flags)
                _lose_the_tuning()
                result = import_toml_to_db(exported, allow_safety_posture=True)
                assert result.rejected == ()
                assert export_text(**flags) == exported
                assert _seed_state() == tuned

    def test_a_restored_box_runs_the_tuned_cadence_loop_state_and_colleague_actions(self) -> None:
        exported = export_text(default_keys_only=True, include_defaults=True)
        _lose_the_tuning()
        import_toml_to_db(exported, allow_safety_posture=True)
        assert Loop.objects.get(name="inbox").delay_seconds == 90
        assert Loop.objects.get(name="arch_review").daily_at == dt.time(5, 30)
        assert Mode.objects.get(name="maintenance").entries["news"] is True
        assert Mode.objects.get(name="afk").allowed_actions == _AFK_ACTIONS
        assert ModeSchedule.objects.get(name="standard").timezone == "UTC"


class TestTheLoopPresetsMatrixImportsOntoEachModesEntries(TestCase):
    def setUp(self) -> None:
        seed_an_untouched_box()

    def test_a_cell_sets_the_loop_state_in_that_mode(self) -> None:
        result = import_toml_to_db("[loop_presets]\nnews = { maintenance = true }\n")
        assert result.rejected == ()
        assert Mode.objects.get(name="maintenance").entries["news"] is True

    def test_a_loop_the_matrix_does_not_name_keeps_its_state(self) -> None:
        before = dict(Mode.objects.get(name="present").entries)
        import_toml_to_db("[loop_presets]\nnews = { present = false }\n")
        assert Mode.objects.get(name="present").entries == {**before, "news": False}

    def test_the_matrix_wins_over_a_mode_table_that_states_the_same_loop(self) -> None:
        entries = {**Mode.objects.get(name="maintenance").entries, "news": False}
        stated = "\n".join(f"{loop} = {str(on).lower()}" for loop, on in sorted(entries.items()))
        text = f"[modes.maintenance.entries]\n{stated}\n\n[loop_presets]\nnews = {{ maintenance = true }}\n"
        assert import_toml_to_db(text).rejected == ()
        assert Mode.objects.get(name="maintenance").entries["news"] is True

    def test_a_column_for_a_mode_the_file_does_not_ship_refuses_the_whole_import(self) -> None:
        result = import_toml_to_db("[loop_presets]\nnews = { nonsense = true }\n")
        assert [(row.scope, row.reason) for row in result.rejected] == [("modes.nonsense", "unknown modes entry")]

    def test_the_shipped_matrix_imports_to_nothing(self) -> None:
        result = import_toml_to_db(_SHIPPED_TEXT, allow_safety_posture=True)
        assert result.rejected == ()
        assert result.written == ()

    def _tune_present_with_a_custom_loop(self) -> str:
        template = Loop.objects.order_by("name").first()
        assert template is not None
        template.pk = None
        template.name = "home-grown"
        template.save()
        present = Mode.objects.get(name="present")
        tuned = next(loop for loop, on in sorted(present.entries.items()) if on)
        Mode.objects.filter(name="present").update(entries={**present.entries, tuned: False, "home-grown": False})
        return tuned

    def test_an_ordinary_import_of_the_shipped_file_keeps_preset_tuning_beside_a_custom_loop(self) -> None:
        tuned = self._tune_present_with_a_custom_loop()

        result = import_toml_to_db(_SHIPPED_TEXT, allow_safety_posture=True)

        assert result.rejected == ()
        entries = Mode.objects.get(name="present").entries
        assert (entries[tuned], entries["home-grown"]) == (False, False)

    def test_a_cell_that_is_not_a_boolean_refuses_the_import_and_changes_nothing(self) -> None:
        before = dict(Mode.objects.get(name="present").entries)

        result = import_toml_to_db('[loop_presets]\nnews = { present = "true" }\n')

        assert [row.reason for row in result.rejected] == ["invalid: loop_presets.news.present must be a boolean"]
        assert Mode.objects.get(name="present").entries == before


class TestAnImportNeverRemovesAValue(TestCase):
    def setUp(self) -> None:
        seed_an_untouched_box()
        ConfigSetting.objects.set_value("provision_max_concurrency", 4)
        Loop.objects.filter(name="inbox").update(delay_seconds=90)

    def test_an_ordinary_import_never_clears_an_override_the_file_states_at_the_default(self) -> None:
        result = import_toml_to_db(_SHIPPED_TEXT, allow_safety_posture=True)
        assert result.written == ()
        assert ConfigSetting.objects.get(key="provision_max_concurrency").value == 4
        assert Loop.objects.get(name="inbox").delay_seconds == 90
