"""teatree.core.models.loop_preset — Mode + ModeOverride behaviour.

The total entry map (``state_for``), the colleague-action allow-list, the single-live-override
contract, and the token-outage auto-engage manager methods.
"""

import datetime as dt
from io import StringIO

import django.test
import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.utils import timezone

from teatree.core.colleague_actions import OWN_MR_ACTIONS
from teatree.core.models import Mode, ModeOverride
from teatree.core.models.preset_totality import totalized_entries
from teatree.loops.preset_seed import seed_default_presets_and_schedules


class TestModeCarriesOnlyTheLoopTableAndItsAllowList(django.test.SimpleTestCase):
    """A mode is its ``entries`` table plus its colleague-action allow-list — nothing else."""

    def test_no_posture_boolean_survives_on_the_model(self) -> None:
        field_names = {field.name for field in Mode._meta.get_fields()}
        assert {"defers_questions", "pauses_self_pump", "presence_sensitive"} & field_names == set()

    def test_a_mode_allows_no_colleague_action_unless_it_lists_it(self) -> None:
        assert Mode(entries={}).allows("review_request_post") is False
        assert Mode(entries={}, allowed_actions=["review_request_post"]).allows("review_request_post") is True
        assert Mode(entries={}, allowed_actions=["*"]).allows_every_action is True


class TestLoopPresetIsTotal(django.test.SimpleTestCase):
    def test_state_for_reads_the_stored_opinion(self) -> None:
        preset = Mode(entries={"review": False, "dispatch": True})
        assert preset.state_for("review") is False
        assert preset.state_for("dispatch") is True

    def test_a_loop_the_table_never_names_reads_off(self) -> None:
        assert Mode(entries={}).state_for("absent") is False

    def test_a_non_bool_value_reads_off_rather_than_truthy(self) -> None:
        assert Mode(entries={"review": "off"}).state_for("review") is False


@django.test.override_settings(USE_TZ=True, TIME_ZONE="UTC")
class TestModeCleanRefusesAMaskThatOnlyConsumesDisk(django.test.TestCase):
    """The admin writes ``entries`` raw, so ``clean()`` holds the shape the edit seams refuse."""

    def test_backup_with_every_reclaim_loop_quiet_is_refused(self) -> None:
        mode = Mode(name="probe", entries=totalized_entries({"db_backup": True}))
        with pytest.raises(ValidationError, match="keeps db_backup admitted while every reclaim loop is quiet"):
            mode.full_clean()

    def test_an_admitted_reclaim_loop_relieves_it(self) -> None:
        Mode(name="probe", entries=totalized_entries({"db_backup": True, "resource_pressure": True})).full_clean()


class TestLoopPresetOverride(django.test.TestCase):
    def test_set_override_keeps_a_single_row(self) -> None:
        ModeOverride.objects.set_override("a", reason="test override")
        ModeOverride.objects.set_override("b", reason="test override")
        assert ModeOverride.objects.count() == 1
        assert ModeOverride.objects.current().preset_name == "b"

    def test_a_lapsed_expectation_never_clears_the_override(self) -> None:
        # A5/A7: no override auto-clears. `expected_lift_at` is advisory — the watcher
        # reminds against it, and the row stands until someone lifts it deliberately.
        ModeOverride.objects.set_override(
            "a", reason="test override", expected_lift_at=timezone.now() - dt.timedelta(minutes=1)
        )
        override = ModeOverride.objects.current()
        assert override is not None
        assert override.preset_name == "a"

    def test_an_override_set_without_an_expectation_carries_none(self) -> None:
        ModeOverride.objects.set_override("a", reason="test override")
        assert ModeOverride.objects.current().expected_lift_at is None


@django.test.override_settings(USE_TZ=True, TIME_ZONE="UTC")
class TestTokenOutageAutoEngage(django.test.TestCase):
    def setUp(self) -> None:
        Mode.objects.create(name="token-outage", entries={"inbox": True})
        self.reset = timezone.now() + dt.timedelta(hours=2)

    def test_always_engages_when_usage_window_is_parked(self) -> None:
        assert ModeOverride.objects.auto_engage_token_outage(resets_at=self.reset) is True
        override = ModeOverride.objects.current()
        assert override.preset_name == "token-outage"
        assert override.expected_lift_at == self.reset

    def test_never_overwrites_a_live_user_override(self) -> None:
        ModeOverride.objects.set_override("present", reason="user hold")
        assert ModeOverride.objects.auto_engage_token_outage(resets_at=self.reset) is False
        assert ModeOverride.objects.current().preset_name == "present"

    def test_no_op_when_the_token_outage_preset_is_absent(self) -> None:
        Mode.objects.filter(name="token-outage").delete()
        assert ModeOverride.objects.auto_engage_token_outage(resets_at=self.reset) is False
        assert ModeOverride.objects.current() is None

    def test_clear_removes_only_an_auto_engaged_override(self) -> None:
        ModeOverride.objects.auto_engage_token_outage(resets_at=self.reset)
        assert ModeOverride.objects.clear_auto_engaged_token_outage() is True
        assert ModeOverride.objects.current() is None

    def test_clear_leaves_a_user_override_intact(self) -> None:
        ModeOverride.objects.set_override("present", reason="user hold")
        assert ModeOverride.objects.clear_auto_engaged_token_outage() is False
        assert ModeOverride.objects.current().preset_name == "present"


class TestEachOwnMergeRequestActionIsHeldOnItsOwn(django.test.TestCase):
    """The shipped maintenance mode lists every follow-up of our merge requests, and holding one holds exactly it."""

    def test_holding_one_action_through_the_preset_edit_holds_that_action(self) -> None:
        for held in sorted(OWN_MR_ACTIONS):
            with self.subTest(held=held):
                Mode.objects.filter(name="maintenance").delete()
                seed_default_presets_and_schedules()

                call_command("loop_preset", "edit", "maintenance", "--action", f"{held}=hold", stdout=StringIO())

                mode = Mode.objects.get(name="maintenance")
                assert {action for action in OWN_MR_ACTIONS if not mode.allows(action)} == {held}
