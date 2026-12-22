"""Pre-ship visual-QA browser gate.

Judges and gates on a single :class:`~teatree.visual_qa.VisualQAReport`
input, self-contained from the rest of ``gates.py``. ``pr.py`` imports
``run_visual_qa_gate`` from here directly and keeps re-exporting it as
``_run_visual_qa_gate``, so the existing
``patch.object(pr, "_run_visual_qa_gate")`` test seams keep resolving
against ``pr``'s own namespace.
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

from teatree import visual_qa
from teatree.core.management.commands._e2e_resolvers import resolve_visual_qa_base_url
from teatree.core.modelkit.gate_verdict import Pass, Refuse, Unknown, Verdict, evaluate_gate
from teatree.core.models import Ticket, Worktree
from teatree.core.overlay_loader import get_overlay
from teatree.core.runners.service_launch import ServiceLauncher
from teatree.types import VisualQASummary
from teatree.utils import git
from teatree.utils.run import CommandFailedError

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase


class VisualQAGateFailure(TypedDict):
    allowed: bool
    error: str
    visual_qa: VisualQASummary
    report_markdown: str
    hint: str


_VISUAL_QA_NOT_RUN_HINT = (
    "Repair what the error names (browser: `playwright install chromium`; checkout server or stack: start it; "
    "diff: fetch the base ref) and retry, or pass --skip-visual-qa '<reason>' to bypass on purpose."
)


def _visual_qa_verdict(report: visual_qa.VisualQAReport) -> Verdict:
    if report.total_errors:
        return Refuse(f"Visual QA found {report.total_errors} blocking finding(s).")
    if report.not_run_reason:
        return Unknown(f"the check could not run ({report.not_run_reason})")
    if report.server_failure:
        return Unknown(f"the checkout server failed ({report.server_failure})")
    if report.unchecked:
        return Unknown(", ".join(f"{path}: {reason}" for path, reason in report.unchecked_reasons.items()))
    return Pass()


def _server(worktree: Worktree, overlay: "OverlayBase", repo_path: str) -> visual_qa.ServerSpec | None:
    command = overlay.visual_qa_server(worktree)
    if command is None:
        return None
    return visual_qa.ServerSpec(
        command, repo_path, lambda: ServiceLauncher(worktree, "visual_qa", overlay=overlay).prepare(strict=True)
    )


def run_visual_qa_gate(ticket: Ticket, worktree: Worktree, *, skip_reason: str = "") -> VisualQAGateFailure | None:
    """Judge the invoking worktree and replace its recorded Visual QA result."""
    repo_path = worktree.checkout_path
    overlay = get_overlay(ticket.overlay or None)
    result = evaluate_gate(
        "visual_qa",
        collect=lambda: visual_qa.evaluate(
            read_diff=lambda: visual_qa.changed_files(repo=repo_path),
            overlay=overlay,
            base_url=lambda: resolve_visual_qa_base_url(worktree),
            skip_reason=skip_reason,
            server=lambda: None if skip_reason else _server(worktree, overlay, repo_path),
        ),
        judge=_visual_qa_verdict,
    )
    report = result.evidence
    if report is None and skip_reason:
        cause = result.verdict.cause if isinstance(result.verdict, Unknown) else result.render()
        report = visual_qa.VisualQAReport(targets=[], not_run_reason=cause, skipped_reason=f"--skip: {skip_reason}")
    if report is not None:
        summary = report.summary()
        try:
            head_sha = git.head_sha(repo=repo_path) or "unavailable"
        except (CommandFailedError, OSError):
            head_sha = "unavailable"
        summary["repo_path"] = str(Path(repo_path).resolve())
        summary["head_sha"] = head_sha
        if skip_reason:
            summary["bypass"] = {
                "reason": skip_reason,
                "head_sha": head_sha,
                "at": datetime.now(UTC).isoformat(),
            }
            summary["report_markdown"] += (
                f"\nBypass head: `{summary['bypass']['head_sha']}`; at: {summary['bypass']['at']}\n"
            )
        ticket.merge_extra(set_keys={"visual_qa": summary})

    if result.passed or skip_reason:
        return None
    return VisualQAGateFailure(
        allowed=False,
        error=result.render(),
        visual_qa=report.summary() if report is not None else VisualQASummary(),
        report_markdown=visual_qa.format_report(report) if report is not None else "",
        hint=(
            _VISUAL_QA_NOT_RUN_HINT
            if isinstance(result.verdict, Unknown)
            else "Fix the findings, or pass --skip-visual-qa <reason> to bypass."
        ),
    )
