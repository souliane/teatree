"""Every ``t3`` verb the quote gate reads as a post is a command the CLI resolves, read as the CLI reads it.

A verb the CLI no longer has matches nothing an agent can run, and a positional body read with the wrong
options would take an option's value for the body, so both tables are held to the command tree.
"""

import click
import pytest
from typer.main import get_command

from teatree.cli import app, register_overlay_commands
from teatree.cli.proxy_resolution import resolve_click_command
from teatree.cli_reference import command_paths
from teatree.hooks._command_parser import T3_PUBLISH_VERBS
from teatree.hooks._t3_positional_body import POSITIONAL_BODIES

_BODY_ARGUMENTS = frozenset({"body", "note"})


@pytest.fixture(scope="module")
def paths() -> set[str]:
    register_overlay_commands(allowlist={"t3-teatree"})
    return command_paths(app)


def test_every_t3_publish_verb_is_a_command(paths: set[str]) -> None:
    assert [verb for verb in T3_PUBLISH_VERBS if not any(path.endswith(f" {verb}") for path in paths)] == []


def test_every_positional_body_is_read_where_its_command_takes_it(paths: set[str]) -> None:
    root = get_command(app)
    read: dict[tuple[str, str], tuple[str, frozenset[str]]] = {}
    for (group, verb), body in POSITIONAL_BODIES.items():
        path = next(path for path in sorted(paths) if path.endswith(f" {group} {verb}"))
        command, _ = resolve_click_command(root, path.split()[1:], base_name="t3")
        arguments = [param.name or "" for param in command.params if isinstance(param, click.Argument)]
        value_options = frozenset(
            option
            for param in command.params
            if isinstance(param, click.Option) and not param.is_flag and not param.count
            for option in (*param.opts, *param.secondary_opts)
        )
        read[group, verb] = (arguments[body.position], value_options)
    assert {key: (name in _BODY_ARGUMENTS, options) for key, (name, options) in read.items()} == {
        key: (True, body.value_options) for key, body in POSITIONAL_BODIES.items()
    }
    assert {f"{group} {verb}" for group, verb in POSITIONAL_BODIES} <= set(T3_PUBLISH_VERBS)
