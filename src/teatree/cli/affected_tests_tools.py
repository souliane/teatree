"""``t3 tool affected-tests`` — safety-biased incremental test selection.

Registers onto the shared ``tool_app`` (side-effect import from ``cli/__init__``,
mirroring ``push_gate_tools`` / ``test_path_mirror_tools``). The selection logic lives
in :mod:`teatree.quality.affected_tests`; this module is the thin CLI surface — it
builds the selection for the current diff and prints it as a human report, JSON,
``--pytest-args`` (for ``uv run pytest``), or an ``--explain`` chain.

The impact engine is the tach pytest plugin; this tool decides FULL-vs-scoped, emits the
plugin invocation for a scoped run, and reports the escalation force-keep layer applied
over the plugin's deselection. Informational only: it never exits non-zero and never
gates a push. The CI shards enforce the whole-tree coverage floor.
"""

import json
from functools import partial
from pathlib import Path
from typing import Any

import typer

from teatree.core.invocation_cwd import invocation_cwd
from teatree.quality.affected_tests import Selection, build_selection


def _selection_as_dict(selection: Selection) -> dict[str, Any]:
    return {
        "full": selection.full,
        "reason": selection.reason,
        "create_db": selection.create_db,
        "base_ref": selection.base_ref,
        "pytest_args": selection.pytest_args(),
        "force_keep": list(selection.force_keep),
        "doctest_targets": list(selection.doctest_targets),
        "changed_src": list(selection.changed_src),
        "changed_tests": list(selection.changed_tests),
        "changed_reference_mapped": list(selection.changed_reference_mapped),
        "scenarios": list(selection.scenarios),
        "surface_keep": list(selection.surface_keep),
        "warnings": list(selection.warnings),
        "reasons": [{"test": r.test, "kind": r.kind, "chain": list(r.chain)} for r in selection.reasons],
    }


def affected_tests_command(
    base: str = typer.Option(
        "origin/main", "--base", help="Merge-base ref for the changed set. An empty base selects every test."
    ),
    *,
    repo: Path = typer.Option(invocation_cwd, "--repo", help="Repo root (default: where t3 was invoked)"),
    output_json: bool = typer.Option(False, "--json", help="Emit the machine-readable selection."),
    pytest_args: bool = typer.Option(
        False, "--pytest-args", help="Emit the pytest positional args (for `uv run pytest`)."
    ),
    explain: str | None = typer.Option(
        None, "--explain", help="Trace the force-keep reason for a test path, or 'all' for every force-kept test."
    ),
) -> None:
    """Select the pytest tests a diff affects — the tach plugin deselects, we force-keep.

    Local runs use this selection. The CI shards run every test and measure
    whole-tree coverage. Any change the
    classifier cannot prove local (conftest/settings/migrations/data files/deletions/
    files outside the modelled roots) degrades to a whole-tree FULL run with the plugin
    off.

    ``--repo`` defaults to :func:`~teatree.core.invocation_cwd.invocation_cwd`, not
    ``Path.cwd()`` — under the containerized host launcher the process cwd is
    the image WORKDIR, not the invoking worktree, so selecting against ``Path.cwd()``
    built a selection for the wrong checkout entirely.
    """
    from teatree.eval.surface_map import surface_selection

    selection = (
        Selection(full=True, reason="whole suite requested", base_ref=base)
        if not base
        else build_selection(repo, base_ref=base, read_surface=partial(surface_selection, repo))
    )

    if output_json:
        typer.echo(json.dumps(_selection_as_dict(selection), indent=2))
        return
    if pytest_args:
        typer.echo(" ".join(selection.pytest_args()))
        return
    if explain is not None:
        target = None if explain in {"", "all"} else explain
        for line in selection.explain(target):
            typer.echo(line)
        return

    typer.echo(selection.report())
    typer.echo(f"reason: {selection.reason}")
    for warning in selection.warnings:
        typer.echo(f"warning: {warning}")


def register(app: typer.Typer) -> None:
    """Register this module's ``t3 tool`` command(s) onto *app* (called from ``cli/__init__``)."""
    app.command("affected-tests")(affected_tests_command)
