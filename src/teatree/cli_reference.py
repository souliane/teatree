"""The live ``t3`` command registry and the deterministic CLI reference renderer.

The Typer/Click introspection lives in :mod:`teatree.cli.command_tree` so ``teatree.cli``
itself can build the skill-command-validity registry from its own app without a
backwards edge. This module re-exports it on a forward edge for the docs checker, the
CLI-reference generator and the static-invocation tests — the public import path
(``from teatree.cli_reference import command_paths``) is unchanged.
"""

from teatree.cli.command_tree import (
    build_cli_reference_from_app,
    command_groups,
    command_options,
    command_paths,
    render_cli_reference_deterministic,
)

__all__ = [
    "build_cli_reference_from_app",
    "command_groups",
    "command_options",
    "command_paths",
    "render_cli_reference_deterministic",
]
