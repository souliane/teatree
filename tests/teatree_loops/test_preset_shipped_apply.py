"""`t3 loop preset apply-shipped`: the explicit step that sets stored presets to the shipped table."""

import io
import json

import django.test
import pytest
from django.core.management import call_command
from typer.testing import CliRunner

from teatree.cli.loop import loop_app
from teatree.core.mode_resolution import colleague_action_allowed
from teatree.core.models import Mode, ModeOverride
from teatree.loops.preset_seed import default_preset_specs, seed_default_presets_and_schedules
from teatree.loops.preset_shipped_apply import loops_apply_shipped_switches_on
from teatree.loops.seed import DEFAULT_LOOPS, seed_default_loops_and_prompts


def _apply(*arguments: str) -> dict[str, object]:
    out = io.StringIO()
    call_command("loop_preset", "apply-shipped", *arguments, "--json", stdout=out)
    return json.loads(out.getvalue())


def _shipped() -> dict[str, tuple[dict[str, bool], list[str]]]:
    return {spec.name: (spec.entries, list(spec.allowed_actions)) for spec in default_preset_specs()}


def _stored() -> dict[str, tuple[dict[str, bool], list[str]]]:
    return {row.name: (row.live_entries, row.allowed_actions) for row in Mode.objects.all()}


class TestApplyShipped(django.test.TestCase):
    def setUp(self) -> None:
        seed_default_loops_and_prompts()
        seed_default_presets_and_schedules()
        loops = sorted(spec.name for spec in DEFAULT_LOOPS)
        masked = dict.fromkeys(loops, False) | {"db_backup": True, "resource_pressure": True}
        Mode.objects.filter(name__in=["present", "afk"]).update(entries=masked)
        Mode.objects.filter(name="afk").update(allowed_actions=["ticket_note"])

    def test_a_seed_leaves_a_hand_edited_preset_as_it_is(self) -> None:
        before = _stored()

        seed_default_presets_and_schedules()

        assert _stored() == before

    def test_it_sets_every_shipped_preset_to_the_table_and_a_second_run_changes_nothing(self) -> None:
        first = _apply()

        assert _stored() == _shipped()
        assert {row["name"] for row in first["presets"] if row["loops"] or row["actions"]} >= {"present", "afk"}
        second = _apply()
        assert [row for row in second["presets"] if row["loops"] or row["actions"]] == []

    def test_a_dry_run_reports_the_change_and_writes_nothing(self) -> None:
        before = _stored()

        report = _apply("afk", "--dry-run")

        assert _stored() == before
        (afk,) = report["presets"]
        assert "news: off -> on" in afk["loops"]
        assert "post_evidence: hold -> allow" in afk["actions"]

    def test_an_unknown_name_refuses_the_whole_run_before_any_write(self) -> None:
        before = _stored()

        with pytest.raises(SystemExit) as refusal:
            call_command("loop_preset", "apply-shipped", "present", "bogus", stdout=io.StringIO(), stderr=io.StringIO())

        assert refusal.value.code == 2
        assert _stored() == before

    def test_applying_the_shipped_afk_lets_the_review_done_reactions_out_and_holds_colleague_review(self) -> None:
        shipped = _shipped()["afk"][1]
        Mode.objects.filter(name="afk").update(allowed_actions=[a for a in shipped if a != "review_done_reaction"])
        ModeOverride.objects.set_override("afk", reason="the preset this apply changes")
        assert not colleague_action_allowed("review_done_reaction")

        (afk,) = _apply("afk")["presets"]

        assert "review_done_reaction: hold -> allow" in afk["actions"]
        assert colleague_action_allowed("review_done_reaction")
        assert not colleague_action_allowed("colleague_pr_review")

    def test_only_the_named_preset_is_set(self) -> None:
        _apply("afk")

        assert _stored()["afk"] == _shipped()["afk"]
        assert _stored()["present"] != _shipped()["present"]


class TestLoopsApplyShippedSwitchesOn(django.test.TestCase):
    def setUp(self) -> None:
        seed_default_loops_and_prompts()
        seed_default_presets_and_schedules()

    def _store(self, preset: str, **states: bool) -> None:
        Mode.objects.filter(name=preset).update(entries=Mode.objects.get(name=preset).entries | states)

    def test_presets_stored_as_shipped_list_nothing(self) -> None:
        assert loops_apply_shipped_switches_on() == {}

    def test_a_loop_stored_off_that_ships_on_is_listed_under_its_preset(self) -> None:
        self._store("present", news=False, backlog_sweep=False)
        self._store("afk", backlog_sweep=False)

        assert loops_apply_shipped_switches_on() == {"afk": ("backlog_sweep",), "present": ("backlog_sweep", "news")}

    def test_a_loop_stored_on_that_ships_off_is_not_listed(self) -> None:
        self._store("maintenance", backlog_sweep=True)

        assert loops_apply_shipped_switches_on() == {}

    def test_a_shipped_preset_with_no_stored_row_is_left_out(self) -> None:
        self._store("afk", backlog_sweep=False)
        Mode.objects.filter(name="afk").delete()

        assert loops_apply_shipped_switches_on() == {}

    def test_it_lists_the_loops_a_dry_run_reports_as_switched_on(self) -> None:
        self._store("present", news=False, backlog_sweep=False, review=False)
        self._store("maintenance", backlog_sweep=True)

        switched_on = ": off -> on"
        reported = {
            row["name"]: tuple(line.removesuffix(switched_on) for line in row["loops"] if line.endswith(switched_on))
            for row in _apply("--dry-run")["presets"]
        }

        assert loops_apply_shipped_switches_on() == {name: loops for name, loops in reported.items() if loops}


class TestThePublicCommand(django.test.TestCase):
    def setUp(self) -> None:
        seed_default_loops_and_prompts()
        seed_default_presets_and_schedules()
        Mode.objects.filter(name="afk").update(allowed_actions=["ticket_note"])

    def test_t3_loop_preset_apply_shipped_reaches_the_command(self) -> None:
        dry = CliRunner().invoke(loop_app, ["preset", "apply-shipped", "afk", "--dry-run", "--json"])

        assert dry.exit_code == 0, dry.output
        assert json.loads(dry.stdout)["dry_run"] is True
        assert Mode.objects.get(name="afk").allowed_actions == ["ticket_note"]

        applied = CliRunner().invoke(loop_app, ["preset", "apply-shipped", "afk"])

        assert applied.exit_code == 0, applied.output
        assert Mode.objects.get(name="afk").allowed_actions == _shipped()["afk"][1]
