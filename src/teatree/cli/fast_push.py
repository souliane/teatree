"""``t3 fast-push`` — leak-gated sub-minute ship for session hand-offs."""

import json
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

import typer

from teatree.core.invocation_cwd import operator_cwd
from teatree.utils.stdin_text import text_or_stdin

if TYPE_CHECKING:
    from teatree.core.push.fast_push import FastPushOutcome


def fast_push(
    message: str = typer.Option("", "--message", "-m", help="Commit message (auto-generated when omitted)."),
    remaining: str = typer.Option(
        "", "--remaining", help="Unfinished work, recorded as a REMAINING: section of the checkpoint commit's message."
    ),
    repo: Path = typer.Option(operator_cwd, "--repo", help="Repository to push (default: where t3 was invoked)."),
    *,
    json_output: bool = typer.Option(False, "--json", help="Emit the outcome as JSON."),
) -> None:
    """Stage, commit and push in one leak-gated step, and open the PR when none is open; an open PR keeps its text.

    Runs ONLY the leak gate (secret-scan) —
    in-process, fail-closed — and skips every other hook/gate. Any leak
    finding refuses the push and prints the offending path.
    """
    message = text_or_stdin(message)
    from teatree.core.push.fast_push import FastPusher

    outcome = FastPusher(repo=(operator_cwd() / repo).resolve(), message=message, remaining=remaining).run()
    if json_output:
        typer.echo(json.dumps(asdict(outcome)))
    else:
        _echo_outcome(outcome)
    if not outcome.ok or outcome.pr_refusal:
        raise typer.Exit(code=1)


def _echo_outcome(outcome: "FastPushOutcome") -> None:
    from teatree.core.push.pr_withheld import EMPTY_DELTA_PR_SKIP, HELD_PR_SKIP, OPEN_REQUEST_UNREAD_PR_SKIP

    if not outcome.ok:
        typer.echo("fast-push REFUSED — leak gate findings (nothing committed, nothing pushed):")
        for finding in outcome.findings:
            location = finding.path or "-"
            typer.echo(f"  [{finding.gate}] {location}: {finding.detail}")
        return
    typer.echo(f"fast-push OK on '{outcome.branch}' (gates: {', '.join(outcome.executed_gates)})")
    typer.echo(f"  committed: {outcome.committed}  pushed: {outcome.pushed}")
    if outcome.pr_url:
        typer.echo(f"  PR {outcome.pr_action}: {outcome.pr_url}")
    elif outcome.pr_action == "skipped":
        typer.echo("  PR skipped: no gh/glab forge detected for the origin remote")
    elif outcome.pr_action in {EMPTY_DELTA_PR_SKIP, HELD_PR_SKIP, OPEN_REQUEST_UNREAD_PR_SKIP}:
        typer.echo(f"  PR skipped: {outcome.pr_skip_reason}")
    elif outcome.pr_refusal:
        typer.echo(f"  PR REFUSED (the push landed): {outcome.pr_refusal}")
