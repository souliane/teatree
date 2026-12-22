"""``t3 <overlay> gate <name> status|disable|enable`` — the per-gate self-rescue commands.

Each keyed subgroup flips its gate's durable DB-home kill-switch. These tests drive the
command through the real overlay Typer app (the same surface ``t3 <overlay> gate …`` hits)
against a real-schema control store and assert the DB effect — the Django-free cold read/write IS the
behaviour under test.
"""

import pytest
import typer
from typer.testing import CliRunner

from hooks.scripts.teatree_settings import teatree_bool_setting
from teatree.cli.overlay import OverlayAppBuilder
from teatree.cli.teatree_gate import (
    GATE_RELAXATION_GATE_KEY,
    OUT_OF_BAND_MERGE_GATE_KEY,
    SKILL_GATE_KEY,
    SNAPSHOT_BASELINE_GATE_KEY,
    _gate_key_is_enabled,
)
from teatree.config import cold_writer
from teatree.config.control_database import URL_SETTING, describe_target
from tests._control_db_faults import (
    ABSENT_DATABASE,
    DATABASE_WITHOUT_THE_TABLES,
    table_locked_exclusively,
    url_of_a_database_without_the_tables,
    url_of_an_absent_database,
)
from tests._control_store import ControlStore


@pytest.fixture
def app() -> typer.Typer:
    return OverlayAppBuilder(overlay_name="acme", project_path=None).build()


class TestGateStatus:
    def test_status_reports_enabled_when_no_db(self, app: typer.Typer) -> None:
        result = CliRunner().invoke(app, ["gate", "skill-loading", "status"])
        assert result.exit_code == 0, result.output
        assert "ENABLED" in result.output

    @pytest.mark.parametrize("verb", ["status", "disable", "enable"])
    def test_the_group_has_no_top_level_switch_of_its_own(self, app: typer.Typer, verb: str) -> None:
        assert CliRunner().invoke(app, ["gate", verb]).exit_code != 0

    def test_status_reports_disabled_after_disable(self, app: typer.Typer, control_store: ControlStore) -> None:
        assert CliRunner().invoke(app, ["gate", "skill-loading", "disable"]).exit_code == 0
        result = CliRunner().invoke(app, ["gate", "skill-loading", "status"])
        assert result.exit_code == 0, result.output
        assert "DISABLED" in result.output


class TestGateDisableEnable:
    def test_review_refusal_is_an_error_line(
        self, app: typer.Typer, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("T3_CONFIG_WRITE_PHASE", "reviewing")
        result = CliRunner().invoke(app, ["gate", "skill-loading", "disable"])
        assert result.exit_code == 1
        assert "ERROR:" in result.output
        assert "review or critic" in result.output

    def test_disable_fails_loudly_when_the_control_database_is_missing(
        self, app: typer.Typer, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(URL_SETTING, url_of_an_absent_database(control_store))
        result = CliRunner().invoke(app, ["gate", "skill-loading", "disable"])
        assert result.exit_code == 1
        assert "did NOT take" in result.output
        assert ABSENT_DATABASE in result.output
        assert "does not exist" in result.output
        assert "lock timeout" not in result.output

    def test_disable_names_missing_table(
        self, app: typer.Typer, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(URL_SETTING, url_of_a_database_without_the_tables(control_store))
        result = CliRunner().invoke(app, ["gate", "skill-loading", "disable"])
        assert result.exit_code == 1
        assert DATABASE_WITHOUT_THE_TABLES in result.output
        assert "no teatree_config_setting table" in result.output

    def test_disable_names_the_locked_table(
        self, app: typer.Typer, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cold_writer, "_LOCK_TIMEOUT", "200ms")
        with table_locked_exclusively(control_store):
            result = CliRunner().invoke(app, ["gate", "skill-loading", "disable"])
        assert result.exit_code == 1
        assert describe_target(control_store.url) in result.output
        assert "lock timeout" in result.output

    def test_disable_fails_loudly_when_a_seeded_row_stays_enabled(
        self, app: typer.Typer, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        control_store.set_setting(SKILL_GATE_KEY, value=True)
        target = describe_target(control_store.url)
        monkeypatch.setattr(
            cold_writer,
            "write_setting",
            lambda *_args, **_kwargs: cold_writer.WriteOutcome(cold_writer.WriteResult.WROTE, target),
        )
        result = CliRunner().invoke(app, ["gate", "skill-loading", "disable"])
        assert result.exit_code == 1
        assert "did NOT take" in result.output
        assert f"write landed at {target}" in result.output
        assert "read-back says the gate is still ENABLED" in result.output
        assert control_store.setting(SKILL_GATE_KEY) is True

    def test_disable_writes_false(self, app: typer.Typer, control_store: ControlStore) -> None:
        result = CliRunner().invoke(app, ["gate", "skill-loading", "disable"])
        assert result.exit_code == 0, result.output
        assert control_store.setting(SKILL_GATE_KEY) is False
        assert _gate_key_is_enabled(SKILL_GATE_KEY) is False

    def test_enable_writes_true(self, app: typer.Typer, control_store: ControlStore) -> None:
        result = CliRunner().invoke(app, ["gate", "skill-loading", "enable"])
        assert result.exit_code == 0, result.output
        assert control_store.setting(SKILL_GATE_KEY) is True
        assert _gate_key_is_enabled(SKILL_GATE_KEY) is True

    def test_disable_then_enable_round_trips(self, app: typer.Typer, control_store: ControlStore) -> None:
        runner = CliRunner()
        assert runner.invoke(app, ["gate", "skill-loading", "disable"]).exit_code == 0
        assert _gate_key_is_enabled(SKILL_GATE_KEY) is False
        assert runner.invoke(app, ["gate", "skill-loading", "enable"]).exit_code == 0
        assert _gate_key_is_enabled(SKILL_GATE_KEY) is True

    def test_foreign_push_toggle_reaches_hook_reader(self, app: typer.Typer, control_store: ControlStore) -> None:
        runner = CliRunner()
        disabled = runner.invoke(app, ["gate", "foreign-push", "disable"])
        assert disabled.exit_code == 0, disabled.output
        assert describe_target(control_store.url) in disabled.output
        assert teatree_bool_setting("foreign_branch_push_gate_enabled") is False
        enabled = runner.invoke(app, ["gate", "foreign-push", "enable"])
        assert enabled.exit_code == 0, enabled.output
        assert teatree_bool_setting("foreign_branch_push_gate_enabled") is True

    def test_raw_pid_kill_toggle_reaches_hook_reader(self, app: typer.Typer, control_store: ControlStore) -> None:
        runner = CliRunner()
        assert runner.invoke(app, ["gate", "raw-pid-kill", "disable"]).exit_code == 0
        assert teatree_bool_setting("raw_pid_kill_gate_enabled") is False
        assert runner.invoke(app, ["gate", "raw-pid-kill", "enable"]).exit_code == 0
        assert teatree_bool_setting("raw_pid_kill_gate_enabled") is True


class TestGateKeyFailsOpen:
    """A gate switch reads enabled on a missing DB or a non-bool value, so the reported status matches the gate."""

    def test_enabled_with_no_db(self) -> None:
        assert _gate_key_is_enabled(SKILL_GATE_KEY) is True

    def test_enabled_on_non_bool_value(self, control_store: ControlStore) -> None:
        control_store.set_setting(SKILL_GATE_KEY, "oops")
        assert _gate_key_is_enabled(SKILL_GATE_KEY) is True


class TestSnapshotBaselineGate:
    """``t3 <overlay> gate snapshot-baseline disable|enable`` — the attestation self-rescue."""

    def test_disable_writes_false_and_is_reflected(self, app: typer.Typer, control_store: ControlStore) -> None:
        result = CliRunner().invoke(app, ["gate", "snapshot-baseline", "disable"])
        assert result.exit_code == 0, result.output
        assert control_store.setting(SNAPSHOT_BASELINE_GATE_KEY) is False
        assert _gate_key_is_enabled(SNAPSHOT_BASELINE_GATE_KEY) is False

    def test_enabled_by_default_when_no_db(self) -> None:
        assert _gate_key_is_enabled(SNAPSHOT_BASELINE_GATE_KEY) is True

    def test_round_trips(self, app: typer.Typer, control_store: ControlStore) -> None:
        runner = CliRunner()
        assert runner.invoke(app, ["gate", "snapshot-baseline", "disable"]).exit_code == 0
        assert _gate_key_is_enabled(SNAPSHOT_BASELINE_GATE_KEY) is False
        assert runner.invoke(app, ["gate", "snapshot-baseline", "enable"]).exit_code == 0
        assert _gate_key_is_enabled(SNAPSHOT_BASELINE_GATE_KEY) is True


class TestOutOfBandMergeGate:
    """``t3 <overlay> gate raw-merge disable|enable`` — the raw-merge self-rescue."""

    def test_disable_writes_false_and_is_reflected(self, app: typer.Typer, control_store: ControlStore) -> None:
        result = CliRunner().invoke(app, ["gate", "raw-merge", "disable"])
        assert result.exit_code == 0, result.output
        assert control_store.setting(OUT_OF_BAND_MERGE_GATE_KEY) is False
        assert _gate_key_is_enabled(OUT_OF_BAND_MERGE_GATE_KEY) is False

    def test_enabled_by_default_when_no_db(self) -> None:
        assert _gate_key_is_enabled(OUT_OF_BAND_MERGE_GATE_KEY) is True

    def test_status_reports_state(self, app: typer.Typer, control_store: ControlStore) -> None:
        runner = CliRunner()
        assert "ENABLED" in runner.invoke(app, ["gate", "raw-merge", "status"]).output
        runner.invoke(app, ["gate", "raw-merge", "disable"])
        assert "DISABLED" in runner.invoke(app, ["gate", "raw-merge", "status"]).output


class TestGateRelaxationGate:
    """``t3 <overlay> gate gate-relaxation disable|enable`` — the anti-relaxation self-rescue."""

    def test_disable_writes_false_and_is_reflected(self, app: typer.Typer, control_store: ControlStore) -> None:
        result = CliRunner().invoke(app, ["gate", "gate-relaxation", "disable"])
        assert result.exit_code == 0, result.output
        assert control_store.setting(GATE_RELAXATION_GATE_KEY) is False
        assert _gate_key_is_enabled(GATE_RELAXATION_GATE_KEY) is False

    def test_enabled_by_default_when_no_db(self) -> None:
        assert _gate_key_is_enabled(GATE_RELAXATION_GATE_KEY) is True

    def test_status_reports_state(self, app: typer.Typer, control_store: ControlStore) -> None:
        runner = CliRunner()
        assert "ENABLED" in runner.invoke(app, ["gate", "gate-relaxation", "status"]).output
        runner.invoke(app, ["gate", "gate-relaxation", "disable"])
        assert "DISABLED" in runner.invoke(app, ["gate", "gate-relaxation", "status"]).output

    def test_round_trips(self, app: typer.Typer, control_store: ControlStore) -> None:
        runner = CliRunner()
        assert runner.invoke(app, ["gate", "gate-relaxation", "disable"]).exit_code == 0
        assert _gate_key_is_enabled(GATE_RELAXATION_GATE_KEY) is False
        assert runner.invoke(app, ["gate", "gate-relaxation", "enable"]).exit_code == 0
        assert _gate_key_is_enabled(GATE_RELAXATION_GATE_KEY) is True


class TestDbRowIsolation:
    def test_disable_preserves_other_db_rows(self, app: typer.Typer, control_store: ControlStore) -> None:
        control_store.set_setting("review_skill", "ac")
        result = CliRunner().invoke(app, ["gate", "skill-loading", "disable"])
        assert result.exit_code == 0, result.output
        assert control_store.setting(SKILL_GATE_KEY) is False
        assert control_store.setting("review_skill") == "ac"


class TestOnlyTheKeptSwitchesHaveACommand:
    KEPT = ("foreign-push", "gate-relaxation", "raw-merge", "raw-pid-kill", "skill-loading", "snapshot-baseline")

    def test_the_gate_group_lists_exactly_the_kept_switches(self, app: typer.Typer) -> None:
        gate = typer.main.get_command(app).commands["gate"]
        assert sorted(gate.commands) == list(self.KEPT)

    @pytest.mark.parametrize(
        "name",
        [
            "add-all",
            "answer-first",
            "completion-claim",
            "config-overwrite",
            "cron-loop-shell",
            "delegation",
            "general-purpose",
            "glab-base-remote",
            "main-clone",
            "owner-question",
            "plan",
            "raw-pr-create",
            "standing-goal",
            "standing-grant-ask",
            "unbacked-claim",
            "verbatim-paste",
            "worktree-containment",
        ],
    )
    @pytest.mark.parametrize("verb", ["disable", "enable", "status"])
    def test_a_check_without_a_switch_has_no_gate_command(self, app: typer.Typer, name: str, verb: str) -> None:
        result = CliRunner().invoke(app, ["gate", name, verb])
        assert result.exit_code == 2
        assert "No such command" in result.output
