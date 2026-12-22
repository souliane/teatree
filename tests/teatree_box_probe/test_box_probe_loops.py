"""The loop-presets probe row says when a loop the shipped preset runs is held off, by the stored preset or an order."""

import datetime as dt

from django.test import TestCase
from django.utils import timezone

from teatree.boot.fleet_split import force_off_reason
from teatree.box_probe.box_probe_loops import loop_presets_row
from teatree.box_probe.box_probe_rows import State
from teatree.box_probe.loop_drift import ordered_off_past_due
from teatree.core.models import Loop, Mode
from teatree.loops.enable_verdict import EnablePlanes
from teatree.loops.preset_seed import seed_default_presets_and_schedules

POSTURES = ("present", "afk")


def hold_off_in_stored_postures(loop: str) -> None:
    for posture in POSTURES:
        mode = Mode.objects.get(name=posture)
        mode.entries = {**mode.entries, loop: False}
        mode.save(update_fields=["entries"])


class TestLoopPresetsRow(TestCase):
    def setUp(self) -> None:
        seed_default_presets_and_schedules()

    def test_a_fresh_seed_runs_every_loop_the_shipped_preset_runs(self) -> None:
        row = loop_presets_row()

        assert row.state is State.OK
        assert row.check == "loop-presets"

    def test_a_stored_preset_that_holds_off_a_loop_the_shipped_one_runs_warns_with_the_repair(self) -> None:
        hold_off_in_stored_postures("docs_refresh")

        row = loop_presets_row()

        assert row.state is State.WARN
        assert "docs_refresh" in row.detail
        assert "though the shipped one switches it on" in row.detail
        assert "t3 loop preset apply-shipped" in row.detail

    def test_the_warning_names_each_drifted_loop_and_no_other(self) -> None:
        hold_off_in_stored_postures("docs_refresh")
        hold_off_in_stored_postures("news")

        detail = loop_presets_row().detail

        assert "docs_refresh, news" in detail
        assert "dispatch" not in detail

    def test_a_manual_override_on_a_loop_that_ran_within_its_cadence_is_a_recorded_decision_not_drift(self) -> None:
        hold_off_in_stored_postures("docs_refresh")
        Loop.objects.set_manual_override("docs_refresh", runs=False, reason="the forge move is not finished")
        Loop.objects.filter(name="docs_refresh").update(last_run_at=timezone.now())

        row = loop_presets_row()

        assert row.state is State.OK
        assert "docs_refresh" in row.detail
        assert "owner" in row.detail
        assert "the forge move is not finished" in row.detail
        assert "no lift time" in row.detail

    def test_an_order_that_holds_a_past_due_loop_off_warns_with_its_reason_and_how_to_lift_it(self) -> None:
        Loop.objects.set_manual_override("docs_refresh", runs=False, reason="the forge move is not finished")

        row = loop_presets_row()

        assert row.state is State.WARN
        assert "docs_refresh" in row.detail
        assert "the forge move is not finished" in row.detail
        assert "t3 loop override docs_refresh clear" in row.detail

    def test_a_loop_the_deploys_configuration_holds_off_is_no_order_to_confirm(self) -> None:
        Loop.objects.set_manual_override("docs_refresh", runs=False, reason=force_off_reason("docs_refresh"))
        planes = EnablePlanes.resolve(timezone.now())

        assert ordered_off_past_due(planes, timezone.now()) == ()
        assert loop_presets_row().state is State.OK

    def test_an_order_with_a_lift_day_still_ahead_is_a_planned_pause_not_a_warning(self) -> None:
        lift = timezone.now() + dt.timedelta(days=2)
        Loop.objects.set_manual_override(
            "docs_refresh", runs=False, reason="the forge move is not finished", expected_lift_at=lift
        )

        row = loop_presets_row()

        assert row.state is State.OK
        assert "docs_refresh" in row.detail
        assert "the forge move is not finished" in row.detail
        assert f"{lift:%Y-%m-%d %H:%M} UTC" in row.detail

    def test_a_timed_pause_remains_visible_beside_an_unrelated_preset_warning(self) -> None:
        lift = timezone.now() + dt.timedelta(days=2)
        Loop.objects.set_manual_override("docs_refresh", runs=False, reason="data move", expected_lift_at=lift)
        hold_off_in_stored_postures("news")

        row = loop_presets_row()

        assert row.state is State.WARN
        assert "news" in row.detail
        assert f"{lift:%Y-%m-%d %H:%M} UTC" in row.detail
        assert "data move" in row.detail

    def test_an_elapsed_pause_retains_its_expected_lift_time_in_the_warning(self) -> None:
        lift = timezone.now() - dt.timedelta(days=2)
        Loop.objects.set_manual_override("docs_refresh", runs=False, reason="data move", expected_lift_at=lift)

        row = loop_presets_row()

        assert row.state is State.WARN
        assert f"{lift:%Y-%m-%d %H:%M} UTC" in row.detail
        assert "t3 loop override docs_refresh clear" in row.detail

    def test_a_durable_hold_is_a_recorded_decision_not_drift(self) -> None:
        hold_off_in_stored_postures("docs_refresh")
        Loop.objects.hold("docs_refresh")

        assert loop_presets_row().state is State.OK
