"""No-post preview of the followup mini-loop — the same decisions, none of the consequences.

The followup loop posts under the OWNER's identity, so a change to *who may be nagged*
is checked here rather than by firing a real tick at real merge requests.

The preview runs built-in scanners with two terminal substitutions:

1. **The database is one transaction that is never committed** (:class:`_RolledBackPool`: one
    worker thread whose connection stays in manual-commit mode and is rolled back at the end).
    Scanners claim, update and ``on_commit`` exactly as they do live; every one of those writes
    is discarded with the transaction, so no ``ReviewRequestPost`` claim, ``DeferredQuestion``,
    ``OnBehalfAudit``, ``LoopLease`` or ``Loop.last_run_at`` bump reaches the real rows.
2. **The final Slack call is swapped for a recorder** (the context-scoped suppressor in
    :mod:`teatree.core.egress_transport`). It sits BELOW every gate, so the route, the
    on-behalf approval check and the audit all still run for real and their refusals are
    what the report prints.

Overlay hooks and their scanners are excluded and reported: their forge writes bypass both
substitutions. Built-in scanners keep the live ``collect_scan`` fan-out, ``_is_self_authored``
and ``OnBehalfSlackEgress``. Three ContextVar observers
(authorship, egress attempt, owner question) correlate one row per candidate.

The correlation is per-context, which is why the preview's pool submits each job through
``copy_context().run``: the observers must reach the worker threads, and each thread needs
its own ``_CURRENT_ASSESSMENT`` so two scanners assessing different targets concurrently
cannot attribute one another's verdicts. The live tick's pool carries no caller context.
"""

import logging
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from dataclasses import asdict, dataclass
from functools import partial
from threading import Lock
from typing import Any

from django.db import connection

from teatree.core.colleague_actions import COLLEAGUE_MERGE_REACTION
from teatree.core.on_behalf_egress import EgressAttempt, EgressKind, observe_on_behalf_egress, suppress_on_behalf_egress
from teatree.core.review.mr_state_question import observe_owner_question_creation
from teatree.core.review.review_candidate import (
    AUTHORSHIP_UNPROVEN,
    AuthorshipAssessment,
    AuthorshipVerdict,
    observe_authorship,
)
from teatree.loop.domain_jobs import _run_job
from teatree.loop.job_identity import _ScannerJob
from teatree.loop.overlay_followup_jobs import skip_overlay_followup_hooks
from teatree.loop.phases.scan import SCAN_DEADLINE_SECONDS, ScanOutcome, _ScanResult, collect_scan
from teatree.loop.scanners.scan_deadline import scanner_deadline
from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)

_OWNER_QUESTION_ACTION = "owner_question_create"
_OWNER_DM_ACTION = "owner_dm_post"
_MERGE_REACTION_ACTION = COLLEAGUE_MERGE_REACTION
_REFUSAL_REASONS = {
    AuthorshipVerdict.FOREIGN: "the author is not a configured self identity",
    AuthorshipVerdict.UNREADABLE: AUTHORSHIP_UNPROVEN,
}
#: Actions the authorship guard does NOT gate, so a non-SELF verdict on one is not a
#: breach. ``merge_reaction`` is colleague-facing BY DESIGN — the ``:merge:`` on a
#: colleague's merged merge request is the feature, and it is a self-authored row that
#: the live scanner skips. The other two reach only the owner. Every other action on a
#: non-SELF target is a breach, INCLUDING an action this module has never seen: an
#: unknown colleague-facing egress must fail the gate loudly rather than pass unmapped.
_UNGATED_BY_AUTHORSHIP = frozenset({_MERGE_REACTION_ACTION, _OWNER_QUESTION_ACTION, _OWNER_DM_ACTION})
_CURRENT_ASSESSMENT: ContextVar[AuthorshipAssessment | None] = ContextVar("dry_run_authorship", default=None)
type DryRunJobs = list[_ScannerJob] | Callable[[], list[_ScannerJob]]


@dataclass(slots=True)
class FollowupDryRunCandidate:
    event: str
    target: str
    author: str
    verdict: str
    suppressed_action: str
    outcome: str
    refusal_reason: str
    channel: str = ""
    thread: str = ""


@dataclass(slots=True)
class FollowupDryRunReport:
    """What the followup loop WOULD do, and whether that is safe to let run live.

    ``refused_count`` is descriptive — a foreign or unreadable candidate the guard
    turned away is the guard WORKING, so it never fails the run. ``breach_count`` is
    the gate: it counts action attempts that reached the egress on a target the guard
    did not class as the owner's — what this preview exists to prevent.
    """

    candidates: list[FollowupDryRunCandidate]
    errors: dict[str, str]
    selected_scanners: tuple[str, ...] = ()
    not_previewed: tuple[str, ...] = ()
    live_admission: str = ""

    @property
    def refused_count(self) -> int:
        return sum(
            (candidate.event == "assessment" and candidate.verdict != AuthorshipVerdict.SELF.value)
            or (candidate.event == "action" and candidate.outcome == "refused")
            for candidate in self.candidates
        )

    @property
    def breach_count(self) -> int:
        return len(self.breaches)

    @property
    def breaches(self) -> list[FollowupDryRunCandidate]:
        """Action rows that would act on a target the authorship guard did not clear."""
        return [
            candidate
            for candidate in self.candidates
            if candidate.event == "action"
            and candidate.verdict != AuthorshipVerdict.SELF.value
            and candidate.suppressed_action not in _UNGATED_BY_AUTHORSHIP
        ]

    @property
    def exit_code(self) -> int:
        """0 complete · 1 guard breach · 3 incomplete — usage errors are CLI exit 2.

        Exit 3 means no colleague scanner was selected or an overlay hook was
        excluded, so the preview cannot certify the full selected job set.
        """
        if self.breach_count:
            return 1
        if not self.selected_scanners or self.not_previewed:
            return 3
        return 0

    @property
    def live_admission_line(self) -> str:
        return f"blocked — {self.live_admission}" if self.live_admission else "admitted"

    def as_payload(self) -> dict[str, Any]:
        return {
            "dry_run": True,
            "loop": "followup",
            "candidate_count": len(self.candidates),
            "refused_count": self.refused_count,
            "breach_count": self.breach_count,
            "selected_scanners": list(self.selected_scanners),
            "not_previewed": list(self.not_previewed),
            "live_admission": self.live_admission,
            "exit_code": self.exit_code,
            "candidates": [asdict(candidate) for candidate in self.candidates],
            "errors": self.errors,
        }


class _Recorder:
    def __init__(self) -> None:
        self._entries: list[FollowupDryRunCandidate] = []
        self._lock = Lock()

    @property
    def candidates(self) -> list[FollowupDryRunCandidate]:
        with self._lock:
            return list(self._entries)

    def _append(self, candidate: FollowupDryRunCandidate) -> None:
        with self._lock:
            self._entries.append(candidate)

    def observe_authorship(self, assessment: AuthorshipAssessment) -> None:
        _CURRENT_ASSESSMENT.set(assessment)
        reason = _REFUSAL_REASONS.get(assessment.verdict, "")
        self._append(
            FollowupDryRunCandidate(
                event="assessment",
                target=assessment.target,
                author=assessment.author,
                verdict=assessment.verdict.value,
                suppressed_action="",
                outcome="",
                refusal_reason=reason,
            ),
        )

    def record_action(self, attempt: EgressAttempt) -> None:
        assessment = _CURRENT_ASSESSMENT.get()
        self._append(
            FollowupDryRunCandidate(
                event="action",
                target=attempt.target,
                author=assessment.author if assessment is not None else "",
                verdict=assessment.verdict.value if assessment is not None else AuthorshipVerdict.UNREADABLE.value,
                suppressed_action=attempt.action,
                outcome=attempt.outcome.value,
                refusal_reason=attempt.reason,
                channel=attempt.channel,
                thread=attempt.thread,
            ),
        )

    def record_owner_question(self, mr_url: str) -> None:
        assessment = _CURRENT_ASSESSMENT.get()
        self._append(
            FollowupDryRunCandidate(
                event="action",
                target=mr_url,
                author=assessment.author if assessment is not None else "",
                verdict=assessment.verdict.value if assessment is not None else AuthorshipVerdict.UNREADABLE.value,
                suppressed_action=_OWNER_QUESTION_ACTION,
                outcome="asked",
                refusal_reason="owner-question deduplication and capacity checks passed",
            ),
        )

    @staticmethod
    def suppress_egress(_target: str, _action: str, _kind: EgressKind) -> RawAPIDict:
        return {"ok": True, "ts": "dry-run"}


def _open_uncommitted_transaction() -> None:
    connection.set_autocommit(False)


def _roll_back_and_close() -> None:
    connection.rollback()
    connection.close()


def _run_job_in_the_open_transaction(job: _ScannerJob, *, deadline: float | None = None) -> _ScanResult:
    """Run one job on the preview's worker without closing its connection, then run what the job queued for commit."""
    with scanner_deadline(deadline):
        result = _run_job(job)
        connection.run_and_clear_commit_hooks()
        return result


class _RolledBackPool(ThreadPoolExecutor):
    """One worker whose connection never commits: every write a job makes dies with :meth:`discard_writes`."""

    def __init__(self) -> None:
        super().__init__(max_workers=1, initializer=_open_uncommitted_transaction)

    def submit[**P, T](self, fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> Future[T]:
        return super().submit(partial(copy_context().run, fn, *args, **kwargs))

    def discard_writes(self) -> None:
        super().submit(_roll_back_and_close).result()
        self.shutdown(wait=True, cancel_futures=True)


def _scan_to_completion(jobs: list[_ScannerJob], pool: _RolledBackPool) -> ScanOutcome:
    if not jobs:
        return ScanOutcome()
    return collect_scan(
        pool,
        jobs,
        per_job_timeout=SCAN_DEADLINE_SECONDS,
        overrun_note="past the live deadline; the preview waited for it to finish",
        run_job=_run_job_in_the_open_transaction,
    )


def run_followup_dry_run(jobs_or_builder: DryRunJobs, *, live_admission: str = "") -> FollowupDryRunReport:
    """Run built-in followup scanners with every database write rolled back, posting nothing.

    Everything the live tick decides is decided here, by the live code: the same
    ``collect_scan`` fan-out, the same built-in scanners, the same ``_is_self_authored``
    and ``OnBehalfSlackEgress`` gates. The database writes are rolled back and Slack calls
    are recorded. Overlay hooks and scanners are omitted and named in the report.
    A forge write is recorded and not made, so what follows it reads the unchanged forge: the preview is
    accurate up to the first suppressed forge write.

    *live_admission* is what the live tick's admission gate would say right now (the
    caller reads it from ``loop_block_reasons``); it is REPORTED, never applied — see
    :func:`teatree.loops.loop_table.preview_loop_jobs` for why previewing through the
    gate would answer "nothing to see here" precisely when the loop is masked off.
    """
    recorder = _Recorder()
    pool = _RolledBackPool()
    with (
        observe_authorship(recorder.observe_authorship),
        suppress_on_behalf_egress(recorder.suppress_egress),
        observe_on_behalf_egress(recorder.record_action),
        observe_owner_question_creation(recorder.record_owner_question),
        skip_overlay_followup_hooks() as skipped_hooks,
    ):
        built_jobs = jobs_or_builder if isinstance(jobs_or_builder, list) else jobs_or_builder()
        not_previewed = (*skipped_hooks, *(job.label for job in built_jobs if job.overlay_hook))
        jobs = [job for job in built_jobs if not job.overlay_hook]
        try:
            outcome = _scan_to_completion(jobs, pool)
        finally:
            pool.discard_writes()
    return FollowupDryRunReport(
        candidates=recorder.candidates,
        errors=outcome.errors,
        selected_scanners=tuple(job.scanner.name for job in jobs),
        not_previewed=not_previewed,
        live_admission=live_admission,
    )


def render_followup_dry_run(report: FollowupDryRunReport) -> str:
    scanners = ", ".join(report.selected_scanners) or "<none>"
    lines = [
        (
            f"DRY-RUN followup — {len(report.candidates)} candidate(s), "
            f"{report.refused_count} refused, {report.breach_count} breach(es); no writes"
        ),
        f"live tick would be: {report.live_admission_line}",
        f"scanners selected: {scanners}",
    ]
    if report.not_previewed:
        lines.append(f"NOT PREVIEWED (external writes possible): {', '.join(report.not_previewed)}")
    if not report.selected_scanners:
        lines.append(
            "VACUOUS no colleague scanner was selected — the active posture forbids egress or no "
            "messaging backend is configured, so NOTHING was examined and this run proves nothing",
        )
    lines.extend(
        f"BREACH would act on a non-self target: {breach.suppressed_action} on {breach.target} "
        f"(author {breach.author or '<unreadable>'}, verdict {breach.verdict})"
        for breach in report.breaches
    )
    lines.append("event | target | author | verdict | action | channel | thread | live outcome | reason")
    lines.extend(
        " | ".join(
            (
                candidate.event,
                candidate.target,
                candidate.author or "<unreadable>",
                candidate.verdict,
                candidate.suppressed_action,
                candidate.channel or "-",
                candidate.thread or "-",
                candidate.outcome or "-",
                candidate.refusal_reason or "-",
            ),
        )
        for candidate in report.candidates
    )
    lines.extend(f"WARN {name}: {message}" for name, message in report.errors.items())
    return "\n".join(lines)
