"""``t3 eval transcript-replay`` — replay a real session against invariants.

Holds the replay command plus the file-resolution concern (``--file`` /
``--session`` / ``--latest`` scoped to the cwd's project), so the command body
stays a thin orchestrator next to the resolver it drives.
"""

from pathlib import Path

import typer

from teatree.cli.eval.verdict import LaneResult
from teatree.eval.session_transcript import SessionEvent, parse_session_jsonl
from teatree.eval.transcript_conformance import InvariantResult, render_report, render_report_json, replay
from teatree.eval.transcript_resolver import resolve_transcript

__all__ = [
    "replay_transcript_for_all",
    "resolve_transcript",
    "transcript_replay",
    "transcript_replay_lane",
]


NO_RECORDED_ACTIVITY = "no recorded assistant, tool or hook activity"


def _recorded_activity(event: SessionEvent) -> bool:
    if event.tool_name or event.hook_event or event.hook_exit_code is not None:
        return True
    message = event.raw.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return False
    for block in content:
        match event.type, block:
            case "assistant", {"type": "text" | "thinking" | "redacted_thinking" as kind}:
                value = block.get("data" if kind == "redacted_thinking" else kind)
                if isinstance(value, str) and value.strip():
                    return True
            case "user", {"type": "tool_result", "tool_use_id": str(identifier)} if identifier:
                return True
    return False


def _replay_file(transcript: Path | None) -> list[InvariantResult] | None:
    if transcript is None:
        return None
    events = parse_session_jsonl(transcript.read_text(encoding="utf-8", errors="replace"))
    return replay(events) if any(map(_recorded_activity, events)) else []


def replay_transcript_for_all() -> list[InvariantResult] | None:
    """Replay the latest session. A missing file yields None and an unmeasured file yields no results."""
    return _replay_file(resolve_transcript(latest=True, session=None, file=None))


def transcript_replay_lane(results: list[InvariantResult] | None) -> LaneResult:
    if not results:
        return LaneResult(
            name="transcript-replay",
            cost="model-free",
            passed=True,
            skipped=True,
            detail="no session transcript in scope" if results is None else NO_RECORDED_ACTIVITY,
            setup_hint=None if results is None else "Supply a transcript with recorded activity.",
        )
    failed = sum(1 for result in results if not result.ok)
    return LaneResult(
        name="transcript-replay",
        cost="model-free",
        passed=failed == 0,
        skipped=False,
        detail=f"{len(results)} invariants, {failed} violated",
    )


def transcript_replay(
    latest: bool = typer.Option(True, "--latest/--no-latest", help="Replay the newest session for the cwd's project."),  # noqa: FBT001 — typer boolean flag, not a positional bool foot-gun.
    session: str | None = typer.Option(None, "--session", help="Replay a specific session id (in the cwd's project)."),
    file: Path | None = typer.Option(None, "--file", help="Replay a specific session JSONL file path."),
    output_format: str = typer.Option("text", "--format", help="Report format: text or json."),
) -> None:
    """Replay a real session transcript against teatree behavioural invariants.

    A missing transcript skips with exit code 0. A transcript with no recorded
    activity or an invariant violation exits with code 1. Reports include only
    invariant identifiers, descriptions and event indexes.
    """
    results = _replay_file(resolve_transcript(latest=latest, session=session, file=file))
    if results is None:
        typer.echo("SKIP transcript-replay: no session transcript found in scope", err=True)
        return
    rendered = render_report_json(results) if output_format == "json" else render_report(results)
    typer.echo(rendered)
    if not results:
        typer.echo(NO_RECORDED_ACTIVITY, err=True)
    if not results or any(not result.ok for result in results):
        raise typer.Exit(1)
