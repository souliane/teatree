from pathlib import Path

import click
import typer.main

from teatree.cli.overlay import OverlayAppBuilder

REPO_ROOT = Path(__file__).resolve().parents[2]


def _ticket_group_commands() -> dict[str, click.Command]:
    app = OverlayAppBuilder("t3-teatree", project_path=REPO_ROOT, settings_module="teatree.settings").build()
    return typer.main.get_command(app).commands["ticket"].commands


def test_ticket_group_lists_critic_record() -> None:
    assert (
        _ticket_group_commands()["critic-record"].help
        == "Record a merge critic envelope for the ticket's dispatched head."
    )


def test_ticket_group_describes_return_gaps_as_the_command_does() -> None:
    assert _ticket_group_commands()["return-gaps"].help == "Return guarded legacy gap members to the dream umbrella."


def test_ticket_group_exposes_the_findings_for_a_commit() -> None:
    assert "critic-findings" in _ticket_group_commands()
