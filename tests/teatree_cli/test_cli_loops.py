"""``t3 loops`` CLI group — delegates to the ``loops_list`` mgmt command."""

from unittest.mock import patch

from typer.testing import CliRunner

from teatree.cli import app
from teatree.cli.loops import loops_app

runner = CliRunner()


class TestLoopsListCommand:
    def test_delegates_to_management_command(self) -> None:
        with patch("django.setup"), patch("django.core.management.call_command") as call:
            result = runner.invoke(loops_app, ["list"])

        assert result.exit_code == 0, result.stdout
        call.assert_called_once_with("loops_list")

    def test_passes_json_flag(self) -> None:
        with patch("django.setup"), patch("django.core.management.call_command") as call:
            result = runner.invoke(loops_app, ["list", "--json"])

        assert result.exit_code == 0, result.stdout
        call.assert_called_once_with("loops_list", json_output=True)

    def test_passes_the_by_cost_flag(self) -> None:
        with patch("django.setup"), patch("django.core.management.call_command") as call:
            result = runner.invoke(loops_app, ["list", "--by-cost"])

        assert result.exit_code == 0, result.stdout
        call.assert_called_once_with("loops_list", by_cost=True)


class TestLoopsGroupRegistered:
    def test_loops_group_wired_onto_root_app(self) -> None:
        names = {group.name for group in app.registered_groups}
        assert "loops" in names


class TestNoCommandTicksALoop:
    def test_tick_command_is_gone(self) -> None:
        result = runner.invoke(loops_app, ["tick", "--loop", "inbox"])
        assert result.exit_code == 2
        assert "No such command" in result.output

    def test_run_command_is_gone(self) -> None:
        # The continuous master runner (`t3 loops run`) is retired with the master
        # tick — there is no fleet-wide tick to loop over.
        result = runner.invoke(loops_app, ["run", "--once"])
        assert result.exit_code != 0
