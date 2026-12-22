"""``t3 <overlay> retro`` — the two verbs behind the on-request retro skill.

``finding`` records one confirmed lesson in the consolidation ledger and queues it on the
umbrella host for the backlog sweep to fold into an existing ticket; it is the one thing retro
persists a lesson WITH.

``gate-failures`` extracts a session transcript's gate BLOCKs, classifies each preventable or
environmental, and records them so a recurrence across sessions is observable. It files nothing.
"""

import json
from pathlib import Path
from typing import Annotated

import typer
from django_typer.management import TyperCommand, command, initialize

from teatree.core.management.refusal_exit import refusal_exit_code
from teatree.core.models.dream_gap_ledger import dream_umbrella_url
from teatree.core.review.review_findings import FindingsStore
from teatree.eval.gate_failures import (
    GateFailure,
    classify_gate_failure,
    extract_gate_failures,
    record_gate_failures,
    recurring_fingerprints,
)
from teatree.eval.session_transcript import parse_session_jsonl
from teatree.eval.transcript_resolver import resolve_transcript
from teatree.loops.dream.destination import points_at_core_fix
from teatree.loops.dream.retro_finding import promote_finding, record_finding
from teatree.types import RawAPIDict


class Command(TyperCommand):
    @initialize()
    def init(self) -> None:
        """``t3 <overlay> retro`` group root."""

    @command(name="gate-failures")
    def gate_failures(
        self,
        *,
        file: Annotated[
            str, typer.Option(help="Path to a session JSONL; defaults to the latest in-scope session.")
        ] = "",
        session: Annotated[str, typer.Option(help="A specific session id (in the cwd's project) to read.")] = "",
    ) -> str:
        """Extract a session's gate failures, classify them, and record them.

        A gate failure is a blocking hook error carrying the TEATREE GATE marker, never an
        exit code. Each one is classified preventable / environmental and recorded to the
        durable store, so recurrence across sessions is observable. Emits JSON + a human
        summary; files nothing.
        """
        transcript = resolve_transcript(
            latest=not (file or session),
            session=session or None,
            file=Path(file) if file else None,
        )
        return json.dumps(self._run_gate_failures(transcript))

    def _run_gate_failures(self, transcript: Path | None) -> RawAPIDict:
        if transcript is None:
            self.stdout.write("  SKIP gate-failures: no session transcript found in scope")
            return {"skipped": True, "failures": []}

        events = parse_session_jsonl(transcript.read_text(encoding="utf-8", errors="replace"))
        failures = extract_gate_failures(events, session_id=transcript.stem)
        store = FindingsStore()
        record_gate_failures(store, failures)

        recurring = recurring_fingerprints(failures, store=store)
        views = self._gate_failure_views(failures, recurring=recurring)
        self._print_gate_failure_summary(views)
        return {"skipped": False, "failures": views}

    @staticmethod
    def _gate_failure_views(failures: list[GateFailure], *, recurring: set[str]) -> list[RawAPIDict]:
        views: list[RawAPIDict] = []
        for failure in failures:
            view = failure.as_dict()
            view["verdict"] = classify_gate_failure(failure).value
            view["recurring"] = failure.fingerprint in recurring
            views.append(view)
        return views

    def _print_gate_failure_summary(self, views: list[RawAPIDict]) -> None:
        self.stdout.write(f"  {len(views)} gate failure(s)")
        for view in views:
            recurring_mark = " (recurring)" if view["recurring"] else ""
            self.stdout.write(f"    {view['fingerprint']} [{view['verdict']}]{recurring_mark}: {view['gate']}")

    @command(name="finding")
    def finding(
        self,
        *,
        rule: Annotated[str, typer.Option(help="The rule this session's lesson produced.")] = "",
        citation: Annotated[str, typer.Option(help="The cited mistake from this session that grounds the rule.")] = "",
        destination: Annotated[
            str, typer.Option(help="The durable home the rule belongs in, e.g. skills/ship/SKILL.md.")
        ] = "",
        dry_run: Annotated[bool, typer.Option(help="Report what would be promoted; write nothing.")] = False,
    ) -> str:
        """Record one retro finding in the ledger and queue it for the backlog sweep.

        This is what retro persists a lesson WITH: the finding becomes a VERIFIED
        core-gap ledger row queued on the umbrella host's pending ledger — the same
        drain dreaming Pass 2 uses, so the prose retires itself once the host that
        absorbs it merges.
        Emits the result as JSON; a refusal prints its payload and raises
        ``SystemExit`` (``typer.Exit`` exits 0 under ``call_command``, so a real
        failure would report green).
        """
        result = self._run_finding(rule=rule, citation=citation, destination=destination, dry_run=dry_run)
        code = refusal_exit_code(result)
        if code and self._called_from_command_line:
            self.stdout.write(json.dumps(result))
            raise SystemExit(code)
        return json.dumps(result)

    def _run_finding(self, *, rule: str, citation: str, destination: str, dry_run: bool) -> RawAPIDict:
        missing = [
            name
            for name, value in (("rule", rule), ("citation", citation), ("destination", destination))
            if not value.strip()
        ]
        if missing:
            return {"error": f"retro finding requires: {', '.join(missing)}"}
        if not points_at_core_fix(destination):
            return {
                "error": "retro finding needs a teatree fix path as --destination "
                f"(skills/, src/teatree, scripts/, BLUEPRINT.md), not {destination!r}"
            }

        if not dry_run:
            record_finding(rule=rule, citation=citation, destination=destination)
        umbrella_url = dream_umbrella_url()
        outcome = promote_finding(rule=rule, umbrella_url=umbrella_url, dry_run=dry_run)
        self.stdout.write(
            f"  {outcome.gap_key[:12]}: queued={outcome.queued} withheld={outcome.withheld} — {outcome.reason}"
        )
        return {
            "cluster_key": outcome.gap_key,
            "umbrella_url": umbrella_url,
            "queued": outcome.queued,
            "withheld": outcome.withheld,
            "reason": outcome.reason,
        }
