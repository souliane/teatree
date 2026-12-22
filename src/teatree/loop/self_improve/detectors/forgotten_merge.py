"""``ForgottenMergeDetector`` — a green/mergeable PR the merge loop never merged.

Fires when a standing ``MergeClear`` older than 30 minutes authorises a PR the
forge still reports OPEN — the keystone CLEARED the diff and the loop has not
consumed the authorisation.

Reads the canonical backlog
(:func:`~teatree.core.factory.merge_backlog.unconsumed_actionable_clear_rows`) and
the shared classifier
(:func:`~teatree.core.merge.clear_liveness.classify`) rather than its own query.
Asking the same question from a second, weaker query — "no ``MergeAudit`` row" with
no supersede exclusion and no liveness — would fire on a PR that already merged or
does not exist.

Severity is ``error``: a stalled keystone merge means a green-CI PR is sitting
unmerged, which is the exact failure class § 17.4.4 attests against.  The ladder
ceiling is ``slack`` per the issue plan (statusline → slack); ``auto_fix`` is
``False`` (the loop merges via the keystone transition, never a raw forge merge —
re-issuing the merge is a loop-side action gated by independent review).

The forge reader is injected and defaults to
:func:`~teatree.core.merge.clear_liveness.unverified_reader`, so a detector nobody
wired reports nothing instead of paging on unread rows.
"""

import datetime as dt
from dataclasses import dataclass, field
from typing import ClassVar

from django.db.models import Q
from django.utils import timezone

from teatree.core.factory.report import Severity
from teatree.core.gates.merge_quality_gate import unmet_items
from teatree.core.modelkit.phases import phase_spellings
from teatree.core.models import CriticDispatch, CriticVerdict, DeferredQuestion, Task, TaskAttempt
from teatree.core.models.merge_clear import MergeClear
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.clear_stall_lookup import (
    PROBE_CAP,
    ClearLiveness,
    PrStateReader,
    clear_liveness_probe,
    unverified_reader,
)
from teatree.loop.self_improve.dedup import canonical_key, state_hash
from teatree.loop.self_improve.detectors.base import ActionRung, DetectorReport, DetectorScan

DEFAULT_AGE_THRESHOLD = dt.timedelta(minutes=30)


def _critic_refusal_in_progress(clear: MergeClear, cutoff: dt.datetime) -> bool:
    ticket = clear.ticket
    if ticket is None:
        return False
    verdict = CriticVerdict.objects.latest_for(ticket=ticket, transition="merge", head_sha=clear.reviewed_sha)
    if verdict is None or not unmet_items(verdict):
        return False
    if verdict.recorded_at > cutoff:
        return True
    if (
        Task.objects.filter(
            ticket_id=clear.ticket_id,
            phase__in=[*phase_spellings("coding"), *phase_spellings("debugging")],
            created_at__gt=verdict.recorded_at,
        )
        .exclude(status=Task.Status.FAILED)
        .exists()
    ):
        return True
    return (
        DeferredQuestion.owner_pending()
        .filter(Q(parked_task__ticket_id=clear.ticket_id) | Q(task_session__ticket_id=clear.ticket_id))
        .exists()
    )


def _stall_blocker(clear: MergeClear) -> str:
    ticket = clear.ticket
    if ticket is None:
        return "no_ticket"
    verdict = CriticVerdict.objects.latest_for(ticket=ticket, transition="merge", head_sha=clear.reviewed_sha)
    if verdict is not None:
        unmet = unmet_items(verdict)
        return f"verdict_unmet:{','.join(unmet)}" if unmet else "none_found"
    claim = CriticDispatch.objects.filter(ticket=ticket, transition="merge", head_sha=clear.reviewed_sha).first()
    if claim is None:
        return "no_critic_dispatched"
    if CriticDispatch.exhausted().filter(pk=claim.pk).exists():
        return _spent_budget_blocker(claim)
    return "critic_live" if CriticDispatch.critic_is_active(claim) else "none_found"


def _spent_budget_blocker(claim: CriticDispatch) -> str:
    attempts = TaskAttempt.objects.effective().filter(task_id=claim.task_id).order_by("-pk")
    return f"critic_saturated:{attempts.values_list('failure_kind', flat=True).first() or 'unrecorded'}"


@dataclass(slots=True)
class ForgottenMergeDetector:
    """A CLEAR older than 30 min whose PR the forge still reports OPEN."""

    name: ClassVar[str] = "forgotten_merge"
    tier: ClassVar[str] = "cheap"
    severity: ClassVar[str] = Severity.ERROR
    max_rung: ClassVar[str] = ActionRung.SLACK
    auto_fix: ClassVar[bool] = False

    age_threshold: dt.timedelta = DEFAULT_AGE_THRESHOLD
    read_state: PrStateReader = field(default=unverified_reader)
    probe_cap: int = PROBE_CAP

    def detect(self) -> list[DetectorReport]:
        return self.detect_checked().reports

    def detect_checked(self) -> DetectorScan:
        cutoff = timezone.now() - self.age_threshold
        probe = clear_liveness_probe(issued_before=cutoff, read_state=self.read_state, cap=self.probe_cap)
        from teatree.core.overlay_loader import get_all_overlays

        hooks = (overlay.clear_held_by_critic for overlay in get_all_overlays().values())
        clear_held_by_critic = next((hook for hook in hooks if hook is not None), None)
        stalled = [
            clear
            for clear in probe.of(ClearLiveness.STALLED)
            if clear_held_by_critic is None or not clear_held_by_critic(clear, cutoff=cutoff)
        ]
        unknown = [*probe.of(ClearLiveness.UNVERIFIED), *probe.unprobed]
        reports: list[DetectorReport] = []
        for clear in stalled:
            if _critic_refusal_in_progress(clear, cutoff):
                continue
            pr_identity = f"{clear.slug}#{clear.pr_id}"
            blocker = _stall_blocker(clear)
            reports.append(
                DetectorReport(
                    detector=self.name,
                    dedup_key=canonical_key(self.name, pr_identity),
                    state_hash=state_hash(pr_identity, clear.reviewed_sha, clear.gh_verify_result),
                    severity=self.severity,
                    max_rung=self.max_rung,
                    summary=f"{pr_identity}: CLEAR issued at {clear.issued_at.isoformat()} but not merged ({blocker})",
                    payload={
                        "pr_id": clear.pr_id,
                        "slug": clear.slug,
                        "reviewed_sha": clear.reviewed_sha,
                        "issued_at": clear.issued_at.isoformat(),
                        "blocker": blocker,
                    },
                    auto_fix=self.auto_fix,
                )
            )
        return DetectorScan(
            reports,
            complete=not unknown,
            reason="forge_unknown" if unknown else None,
            protected_keys=frozenset(canonical_key(self.name, f"{clear.slug}#{clear.pr_id}") for clear in unknown),
        )

    def scan(self) -> list[ScanSignal]:
        return [report.to_signal() for report in self.detect()]
