"""The settings-comparison command and the peer forwarding command are gone from the CLI."""

from typer.testing import CliRunner

from teatree.cli import app

runner = CliRunner()


def test_t3_settings_exits_nonzero_as_an_unknown_command() -> None:
    result = runner.invoke(app, ["settings", "compare"])

    assert result.exit_code != 0
    assert "No such command 'settings'." in result.output


def test_t3_peer_exits_nonzero_as_an_unknown_command() -> None:
    result = runner.invoke(app, ["peer", "list"])

    assert result.exit_code != 0
    assert "No such command 'peer'." in result.output
