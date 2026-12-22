"""Pre-ship visual-QA browser gate.

Judges and gates on a single :class:`~teatree.visual_qa.VisualQAReport`
input, self-contained from the rest of ``gates.py``. The recorded answer names
its commit: a pass there is not asked for a second time, so the ship executor
reads what ``pr create`` looked at a moment before.
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

from teatree import visual_qa
from teatree.core.gates.dod_gate import E2E_EVIDENCE_PENDING_KEY
from teatree.core.management.commands._e2e_resolvers import resolve_visual_qa_base_url
from teatree.core.management.commands._ship.browser_suite import BrowserSuite, browser_suite_answer
from teatree.core.modelkit.gate_verdict import Pass, Refuse, Unknown, Verdict, evaluate_gate
from teatree.core.models import Ticket, Worktree
from teatree.core.models.ticket_status import browser_check_waived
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


_UNREAD_HEAD = "unavailable"
_NO_PAGE_SERVER_HINT = (
    "The project's browser suite can answer for this check: name it in the setting e2e_repos and let the repository's "
    "merges wait for it (docs/install.md, step 7). For this commit alone an admin can waive the check: raise that card "
    "with `t3 <overlay> ticket e2e-bypass {ticket} --head-sha {head}`, say in your result that the pull request is not "
    "open, and stop."
)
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
    """Judge the invoking worktree and replace its recorded Visual QA result; a recorded pass at its head stands."""
    repo_path = worktree.checkout_path
    head_sha = _head(repo_path)
    if not skip_reason and _passed_at(ticket, repo_path, head_sha):
        return None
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
    waived = skip_reason or _waiver(ticket, head_sha, passed=result.passed)
    unserved = report is not None and report.no_page_server and not waived
    suite = browser_suite_answer(ticket, worktree) if unserved else None
    passed = result.passed or bool(waived) or suite is not None
    if report is not None:
        summary = report.summary()
        summary |= {"repo_path": str(Path(repo_path).resolve()), "head_sha": head_sha, "passed": passed}
        if waived:
            summary["bypass"] = {"reason": waived, "head_sha": head_sha, "at": datetime.now(UTC).isoformat()}
            summary["report_markdown"] += f"\nBypass head: `{head_sha}`; at: {summary['bypass']['at']}\n"
        elif suite is not None:
            summary["browser_suite"] = suite.value
            summary["report_markdown"] = f"## Visual QA\n\n{suite.line}\n"
        ticket.merge_extra(set_keys={"visual_qa": summary})
    if suite is BrowserSuite.OWED:
        ticket.merge_extra(set_keys={E2E_EVIDENCE_PENDING_KEY: True})

    if passed:
        return None
    return VisualQAGateFailure(
        allowed=False,
        error=result.render(),
        visual_qa=report.summary() if report is not None else VisualQASummary(),
        report_markdown=visual_qa.format_report(report) if report is not None else "",
        hint=_hint(ticket, head_sha, report, unknown=isinstance(result.verdict, Unknown)),
    )


def _hint(ticket: Ticket, head_sha: str, report: visual_qa.VisualQAReport | None, *, unknown: bool) -> str:
    if report is not None and report.no_page_server:
        return _NO_PAGE_SERVER_HINT.format(ticket=ticket.pk, head=head_sha)
    return _VISUAL_QA_NOT_RUN_HINT if unknown else "Fix the findings, or pass --skip-visual-qa <reason> to bypass."


def _head(repo_path: str) -> str:
    try:
        return git.head_sha(repo=repo_path) or _UNREAD_HEAD
    except (CommandFailedError, OSError):
        return _UNREAD_HEAD


def _passed_at(ticket: Ticket, repo_path: str, head_sha: str) -> bool:
    recorded = (ticket.extra or {}).get("visual_qa") or {}
    return (
        head_sha != _UNREAD_HEAD
        and recorded.get("passed") is True
        and recorded.get("head_sha") == head_sha
        and recorded.get("repo_path") == str(Path(repo_path).resolve())
    )


def _waiver(ticket: Ticket, head_sha: str, *, passed: bool) -> str:
    """The reason a person let this commit through without the check; ``""`` when it passed or nobody did."""
    if passed or head_sha == _UNREAD_HEAD or not browser_check_waived(ticket, head_sha):
        return ""
    return "an admin waived the browser check for this commit"
