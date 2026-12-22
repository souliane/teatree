"""Tests for teatree.cli_reference — the live command registry."""

import typer

from teatree.cli import app as real_app
from teatree.cli import register_overlay_commands
from teatree.cli_reference import command_groups, command_paths


def _make_test_app() -> typer.Typer:
    app = typer.Typer(name="demo", no_args_is_help=True)

    @app.command()
    def hello(name: str = "world") -> None:
        """Say hello."""

    sub = typer.Typer(help="Sub commands.")
    app.add_typer(sub, name="sub")

    @sub.command()
    def greet() -> None:
        """Greet someone."""

    return app


class TestCommandRegistry:
    def test_paths_name_every_group_and_leaf(self) -> None:
        assert command_paths(_make_test_app(), base_name="demo") == {
            "demo",
            "demo hello",
            "demo sub",
            "demo sub greet",
        }

    def test_groups_are_the_nodes_with_children(self) -> None:
        assert command_groups(_make_test_app(), base_name="demo") == {"demo", "demo sub"}

    def test_walks_real_t3_app(self) -> None:
        assert {"t3", "t3 config"} <= command_paths(real_app)

    def test_resolves_overlay_proxy_leaves_to_real_typer_app(self) -> None:
        register_overlay_commands(allowlist={"t3-teatree"})
        assert "t3 teatree e2e project" in command_paths(real_app)
