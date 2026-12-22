"""The doctor's status-line check: it asks the installer script whether a status line is set up and able to run."""

from pathlib import Path

import typer

import teatree
from teatree.cli.statusline_script import run_statusline_setup

_REMEDY = "run `t3 setup` to (re)install it"
_NOT_SET_UP = 1
_BROKEN = 2


def check_statusline(repo: Path | None = None) -> bool:
    """OK when a status line is set up, WARN when none is, FAIL when the one set up cannot run."""
    result = run_statusline_setup(repo or Path(teatree.__file__).resolve().parents[2], "--check")
    if result is None:
        typer.echo("WARN  The status-line installer could not run (no bash, or no hooks/scripts/statusline_setup.sh).")
        return True
    if result.exit_code == 0:
        typer.echo(f"OK    {result.output}")
        return True
    typer.echo(f"{'WARN' if result.exit_code == _NOT_SET_UP else 'FAIL'}  {result.output} — {_REMEDY}.")
    return result.exit_code != _BROKEN
