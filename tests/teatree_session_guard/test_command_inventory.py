"""Every command an agent can run and every MCP tool it can call is classified in data, and CI walks the live trees to prove it."""

import asyncio
import importlib
import os
from functools import cache
from unittest.mock import patch

import click
import pytest
import typer
from django.core.management import find_commands, get_commands
from django.core.management.base import BaseCommand
from mcp.server.mcpserver import MCPServer
from typer.main import get_command

import teatree.cli
from teatree.cli.command_tree import command_catalogue, command_groups, command_paths
from teatree.cli.django_groups import DJANGO_GROUPS
from teatree.cli.django_groups_ops import OPS_GROUPS
from teatree.config import OverlayEntry, discover_overlays
from teatree.mcp import (
    agent_mailbox,
    services_forge,
    services_notion,
    services_sentry,
    services_sharepoint,
    services_slack,
    write_tools,
)
from teatree.mcp.server import build_server
from teatree.session_guard.command_inventory import (
    CLI_ROWS,
    MCP_PREFIX,
    MCP_ROWS,
    REPO_POST_VALUE_OPTIONS,
    UNCLASSIFIED,
    ActionKind,
    Destination,
    mcp_row,
    resolve_cli,
)
from teatree.session_guard.session_actions import Ownership, gated_action
from teatree.session_guard.shell_argv import Argv

pytestmark = pytest.mark.usefixtures("factory_scene")

_OWNERSHIP = Ownership(branches=frozenset(), current_branch=lambda _: "scratch", cwd="/wt")
_LAUNCHERS = (
    "t3 teatree",
    "manage.py",
    "uv run manage.py",
    "python manage.py",
    "python -m teatree",
    "python -mteatree",
    "django-admin",
)


def _names(text: str, separator: str = " ") -> list[str]:
    return text.split(separator)


_GATED_CLI = {
    "landing_round settle": ActionKind.FOREIGN_PUSH,
    "landing_round start": ActionKind.FOREIGN_PUSH,
    "notify post": ActionKind.PUBLIC_POST,
    "notify react": ActionKind.PUBLIC_POST,
    "post delete": ActionKind.PUBLIC_POST,
    "post edit": ActionKind.PUBLIC_POST,
    "push": ActionKind.FOREIGN_PUSH,
    "review approve": ActionKind.APPROVE,
    "review approve-live-post": ActionKind.APPROVE,
    "review approve-on-behalf": ActionKind.APPROVE,
    "review post-comment": ActionKind.PUBLIC_POST,
    "review publish-draft-notes": ActionKind.PUBLIC_POST,
    "review publish-findings": ActionKind.PUBLIC_POST,
    "review record": ActionKind.PUBLIC_POST,
    "review reply-to-discussion": ActionKind.PUBLIC_POST,
    "review unapprove": ActionKind.APPROVE,
    "review update-note": ActionKind.PUBLIC_POST,
    "review-request post": ActionKind.PUBLIC_POST,
    "review_request_post": ActionKind.PUBLIC_POST,
    "slack react": ActionKind.PUBLIC_POST,
    "ticket clear": ActionKind.MERGE,
    "ticket merge": ActionKind.MERGE,
}
_GATED_TOOLS = {
    **{f"gitlab_issue_{verb}": ActionKind.PUBLIC_POST for verb in ("close", "create", "note")},
    "pr_merge": ActionKind.MERGE,
    "review_post_comment": ActionKind.PUBLIC_POST,
    "review_post_comments": ActionKind.PUBLIC_POST,
    "review_request_post": ActionKind.PUBLIC_POST,
    "slack_react": ActionKind.PUBLIC_POST,
}


def _command_class(name: str, app_name: str) -> type[BaseCommand] | None:
    module = importlib.import_module(f"{app_name}.management.commands.{name}")
    return getattr(module, "Command", None)


def _leaf_paths(app: typer.Typer, base_name: str) -> set[str]:
    paths = command_paths(app, base_name=base_name)
    childless_groups = {
        group
        for group in command_groups(app, base_name=base_name)
        if not any(path.startswith(f"{group} ") for path in paths)
    }
    return {record.path for record in command_catalogue(app, base_name=base_name)} | childless_groups


def _deployed_commands() -> dict[str, str]:
    # The test settings leave out the static files app, which every deployment installs.
    static_app = "django.contrib.staticfiles"
    static = find_commands(f"{importlib.import_module(static_app).__path__[0]}/management")
    return {**dict.fromkeys(static, static_app), **get_commands()}


@cache
def management_leaves() -> frozenset[str]:
    leaves: set[str] = set()
    for name, app_name in _deployed_commands().items():
        if (command := _command_class(name, app_name)) is None:
            continue
        if (typer_app := getattr(command, "typer_app", None)) is None:
            leaves.add(name)
        else:
            leaves.update(_leaf_paths(typer_app, name))
    return frozenset(leaves)


def overlay_group_names() -> frozenset[str]:
    return frozenset(OverlayEntry.canonical_overlay_name(entry.name) for entry in discover_overlays())


@cache
def typer_leaves() -> frozenset[str]:
    leaves = (path.removeprefix("t3").strip() for path in _leaf_paths(teatree.cli.app, "t3"))
    # An overlay group bridges to the management commands walked above; any test may have registered it on the app already.
    return frozenset(leaf for leaf in leaves if leaf.partition(" ")[0] not in overlay_group_names())


def live_command_paths() -> frozenset[str]:
    paths = typer_leaves() | management_leaves()
    overlay_paths = frozenset(
        f"{group} {subcommand}"
        for group, spec in DJANGO_GROUPS.items()
        for subcommand, _ in spec.subcommands
        if not any(path.startswith(f"{group} {subcommand} ") for path in paths)
    )
    return paths | overlay_paths


def live_tools() -> set[str]:
    server = MCPServer("scratch", tools=write_tools.constructor_tools())
    for register in (
        services_forge.register_gitlab,
        services_slack.register,
        services_notion.register,
        services_sentry.register,
        services_sharepoint.register,
        write_tools.register_callables,
    ):
        register(server)
    with patch.dict(os.environ, {"T3_AGENT_MAILBOX_SOCKET": "/run/mailbox.sock", "T3_AGENT_MAILBOX_TOKEN": "t"}):
        agent_mailbox.register(server)
    served = asyncio.run(build_server().list_tools()) + asyncio.run(server.list_tools())
    return {tool.name for tool in served}


def _verdict(tool: str, tool_input: dict[str, object]) -> ActionKind | None:
    action = gated_action(tool, tool_input, _OWNERSHIP)
    return action.kind if action else None


def _cli_verdict(launcher: str, path: str) -> ActionKind | None:
    return _verdict("Bash", {"command": f"{launcher} {path}"})


def test_the_walk_reaches_the_commands_it_is_anchored_on() -> None:
    paths = live_command_paths()

    assert {"notion fetch", "ci fetch-errors", "review post-comment", "ticket merge", "notify post"} <= paths
    assert {"review_request_post", "migrate", "slack react"} <= paths
    assert len(typer_leaves()) > 200
    assert len(management_leaves()) > 200


def test_the_walk_ignores_the_overlay_groups_another_test_registered_on_the_app() -> None:
    with patch.object(teatree.cli.app, "registered_groups", list(teatree.cli.app.registered_groups)):
        teatree.cli.register_overlay_commands()
        leaves = typer_leaves.__wrapped__()

    assert overlay_group_names()
    assert sorted(leaf for leaf in leaves if leaf.partition(" ")[0] in overlay_group_names()) == []
    assert len(leaves) > 200


def test_every_typer_and_management_leaf_resolves_to_a_row() -> None:
    unclassified = sorted(
        path for path in live_command_paths() if not all(call.classified for call in resolve_cli(path.split()))
    )

    assert unclassified == []


def test_no_row_names_a_command_that_does_not_exist() -> None:
    paths = live_command_paths()

    assert sorted(key for key in CLI_ROWS if not any(p == key or p.startswith(f"{key} ") for p in paths)) == []


def test_a_group_row_never_covers_a_leaf_that_acts_outside_the_factory() -> None:
    covered = sorted(
        leaf
        for group in CLI_ROWS
        for leaf, row in CLI_ROWS.items()
        if leaf.startswith(f"{group} ") and row.action is not None
    )

    assert covered == []


def test_a_command_in_no_row_is_unclassified_never_silence() -> None:
    (call,) = resolve_cli(["frobnicate", "--now"])

    assert call.row is UNCLASSIFIED
    assert not call.classified


class TestCommandInventory:
    @pytest.mark.django_db
    def test_every_tool_the_server_can_expose_has_a_row_and_no_row_names_a_missing_tool(self) -> None:
        tools = live_tools()

        assert {"pr_merge", "notion_comment", "agent_mailbox_send", "agent_mailbox_wait", "gitlab_issue"} <= tools
        assert sorted(f"{MCP_PREFIX}{name}" for name in tools if f"{MCP_PREFIX}{name}" not in MCP_ROWS) == []
        assert sorted(key for key in MCP_ROWS if key.removeprefix(MCP_PREFIX) not in tools) == []


def test_a_teatree_tool_in_no_row_is_a_read_never_silence() -> None:
    assert mcp_row(f"{MCP_PREFIX}added_next_year") is UNCLASSIFIED


def test_every_leaf_gets_one_gated_verdict_whatever_the_launcher() -> None:
    differing = {}
    for path in sorted(live_command_paths()):
        base = _cli_verdict("t3", path)
        spellings = [launcher for launcher in _LAUNCHERS if _cli_verdict(launcher, path) != base]
        if spellings:
            differing[path] = spellings

    assert differing == {}


def test_the_launchers_are_not_all_neutral() -> None:
    assert _cli_verdict("django-admin", "ticket merge 9") is ActionKind.MERGE


def test_a_gated_leaf_keeps_its_kind() -> None:
    assert {path: kind for path, kind in _GATED_CLI.items() if _cli_verdict("t3", path) is not kind} == {}


def test_a_gated_tool_keeps_its_kind() -> None:
    assert {tool: kind for tool, kind in _GATED_TOOLS.items() if _verdict(f"{MCP_PREFIX}{tool}", {}) is not kind} == {}


@pytest.mark.parametrize(
    ("command", "kind"),
    [
        ("manage.py notify --settings send post --channel C1 --text hi", ActionKind.PUBLIC_POST),
        ("manage.py ticket --pythonpath x merge 9", ActionKind.MERGE),
        ("uv run manage.py ticket --settings=teatree.settings merge 9", ActionKind.MERGE),
        ("t3 --quiet teatree ticket merge 9", ActionKind.MERGE),
        ("t3 teatree notify post --text ticket --channel C1", ActionKind.PUBLIC_POST),
        ("t3 teatree review approve --approver merge example-group/a 5", ActionKind.APPROVE),
    ],
)
def test_a_flag_value_that_is_a_command_word_cannot_stand_in_for_the_command(command: str, kind: ActionKind) -> None:
    assert _verdict("Bash", {"command": command}) is kind


@pytest.mark.parametrize(
    "command",
    ["t3 --help", "t3 teatree", "t3 teatree notify send hello --text merge", "t3 loop tick --channel notion"],
)
def test_a_neutral_command_is_not_gated_by_a_word_in_its_arguments(command: str) -> None:
    assert _verdict("Bash", {"command": command}) is None


def _value_options(command: click.Command, words: list[str]) -> set[str]:
    for word in words:
        assert isinstance(command, click.Group)
        child = command.get_command(click.Context(command), word)
        assert child is not None
        command = child
    return {
        opt
        for param in command.params
        if isinstance(param, click.Option) and not param.is_flag and not param.count
        for opt in param.opts
    }


def _live_value_options(path: str) -> set[str]:
    name, *words = path.split()
    if path in typer_leaves():
        return _value_options(get_command(teatree.cli.app), [name, *words])
    typer_app = getattr(_command_class(name, get_commands()[name]), "typer_app", None)
    assert typer_app is not None
    return _value_options(get_command(typer_app), words)


def test_the_option_lookup_reads_the_live_commands_it_is_anchored_on() -> None:
    assert {"--body-file", "--evidence-json"} <= _live_value_options("review post-comment")
    assert {"--reviewed-sha", "--verdict"} <= _live_value_options("review record")


@pytest.mark.parametrize("path", sorted(key for key, row in CLI_ROWS.items() if row.destination is Destination.REPO))
def test_every_value_taking_option_of_a_post_that_names_a_repo_is_one_the_guard_skips(path: str) -> None:
    assert _live_value_options(path) - {"--help"} <= set(REPO_POST_VALUE_OPTIONS)


def test_the_asks_group_describes_the_live_owner_ask_import() -> None:
    assert "--markdown" in dict(OPS_GROUPS["asks"].subcommands)["import"]


def test_ticket_e2e_blocked_is_classified_with_the_public_post_commands() -> None:
    row = CLI_ROWS["ticket e2e-blocked"]
    assert (row.action, row.destination) == (ActionKind.PUBLIC_POST, Destination.REPO)

    for option_form in (("--cause", "egress"), ("--cause=egress",)):
        tail = ["--spec", "acme/web", "--detail", "acme/api is unreachable"]
        argv = Argv(["t3", "teatree", "ticket", "e2e-blocked", "71", "--head-sha", "a" * 40, *option_form, *tail])
        assert argv.words(frozenset(REPO_POST_VALUE_OPTIONS)) == ["teatree", "ticket", "e2e-blocked", "71"]
