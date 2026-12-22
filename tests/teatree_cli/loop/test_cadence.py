"""``t3 loop cadence set`` delegates to the ``loop_cadence`` management command."""

from unittest.mock import patch

from django.core.management import CommandError
from typer.testing import CliRunner

from teatree.cli.loop import loop_app

runner = CliRunner()


class TestLoopCadenceCli:
    def test_set_delegates_the_loop_and_period(self) -> None:
        with patch("django.setup"), patch("django.core.management.call_command") as call:
            result = runner.invoke(loop_app, ["cadence", "set", "dispatch", "900"])

        assert result.exit_code == 0, result.stdout
        call.assert_called_once_with("loop_cadence", "set", "dispatch", "900")

    def test_a_refused_period_exits_non_zero_with_the_reason(self) -> None:
        refusal = CommandError("interval must be a multiple of 60s")
        with patch("django.setup"), patch("django.core.management.call_command", side_effect=refusal):
            result = runner.invoke(loop_app, ["cadence", "set", "dispatch", "90"])

        assert result.exit_code == 1
        assert "multiple of 60s" in result.output
