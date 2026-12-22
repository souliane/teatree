"""Representative ``t3`` command output, rendered deterministically as a documentation fixture.

A small view of what the front-door commands print, next to the exhaustive CLI reference: the rendered ``--help``
of ``t3`` and ``t3 loop``. The output is a pure function of the command tree through the same render seam the
reference uses (pinned width, no env-derived sizing, home paths folded to ``~``), so it is byte-identical everywhere.
"""

from teatree.cli import assemble_front_door_app
from teatree.cli.command_tree import render_help_blocks

# Read-only commands whose help holds no rows, clock or leases.
_REPRESENTATIVE_PATHS: list[list[str]] = [[], ["loop"]]

_HEADER = (
    "# Representative CLI output\n\n"
    "Rendered `--help` output of the front-door `t3` commands, captured deterministically\n"
    "and drift-checked in CI so it stays a current fixture. This is the short companion\n"
    "to the full [CLI reference](../cli-reference.md); edit the CLI, not this file.\n\n"
)


def render_cli_output_snapshot() -> str:
    return _HEADER + render_help_blocks(assemble_front_door_app(), _REPRESENTATIVE_PATHS)
