"""Periodic needs-triage assessor scanner — discover OPEN ``needs-triage`` issues.

Companion to the ``t3:triage-assessor`` shell-denied agent and the interactive
``t3:triaging-issues`` skill. Each tick lists the operator's OPEN ``needs-triage``
issues (via the shared :func:`teatree.loop.scanners.needs_triage_query.needs_triage_issues`),
drops any already carrying a :class:`~teatree.core.models.pending_triage_recommendation.PendingTriageRecommendation`
row, and — behind a cadence + in-flight-task lock — queues ONE headless
``triage_assessing`` task carrying a bounded serialized issue list behind an
ASK-GATE marker.

Two hard invariants (mirroring the disposition scanner's conservative doctrine):

* **Zero host writes.** This scanner NEVER closes, comments on, or relabels an
    issue — it only reads, records owner cards and queues an assessment. Acting on
    an answered card is the mechanical ``apply_triage_answer`` handler's job.
* **Nothing acts autonomously.** The queued task routes to a shell-denied agent
    that RETURNS a typed ``triage_recommendations`` envelope; the recorder persists
    one PENDING ask-gate row per issue. Each tick then settles the rows the factory
    can decide itself and raises one owner card for every other row, with no cap
    (:mod:`teatree.loop.scanners.triage_cards`); an answered card becomes a
    ``triage_assessor.answered`` signal whose mechanical handler does the forge write.

The dedup / last-run / bootstrap-cadence machinery is shared with the other
periodic task-queuing scanners via
:class:`teatree.loop.scanners.phase_cadence.PhaseCadence`; the survivors filter (a
genuine variant — no other scanner reads the forge) stays local. Whether the loop
runs at all is the active preset's opinion, read one layer up.
"""

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

from django.apps import apps
from django.utils import timezone

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.forge_url import LoopAnchorScheme
from teatree.loop.scanners.base import PartialScanError, ScanSignal, resolve_identities
from teatree.loop.scanners.needs_triage_query import _issue_labels, _issue_title, _issue_url, needs_triage_issues
from teatree.loop.scanners.phase_cadence import PhaseCadence
from teatree.loop.scanners.triage_cards import answered_signals, raise_cards
from teatree.types import RawAPIDict

if TYPE_CHECKING:
    from teatree.core.models import PendingTriageRecommendation as _PendingTriageRecommendation

logger = logging.getLogger(__name__)

#: Canonical phase token written to ``Task.phase`` for triage-assessment tasks.
TRIAGE_ASSESSOR_PHASE = "triage_assessing"


@dataclass(slots=True)
class TriageAssessorScanner:
    """Queue a periodic ``triage_assessing`` task for OPEN ``needs-triage`` issues.

    The host and identities are passed explicitly (rather than read from a global at
    scan time) so test setup is deterministic. The scanner itself always scans when
    invoked. Empty issue batches emit a held signal; cadence and in-flight locks
    prevent duplicate work.
    """

    host: CodeHostBackend
    overlay_name: str = ""
    identities: tuple[str, ...] = field(default_factory=tuple)
    repo_slugs: tuple[str, ...] | None = None
    #: Keeps the batch bounded and the DM that reports it reviewable.
    max_issues_per_tick: int = 10
    cadence_hours: int = 0
    name: str = "triage_assessor"

    def scan(self) -> list[ScanSignal]:
        """Apply answered cards and card the open recommendations, then queue the next assessment when due."""
        answered = answered_signals(self.overlay_name)
        raise_cards(self.host, self.overlay_name)
        try:
            return [*answered, *self._assess()]
        except PartialScanError as exc:
            exc.signals = [*answered, *exc.signals]
            raise

    def _assess(self) -> list[ScanSignal]:
        assignees = resolve_identities(self.host, self.identities)
        cadence = PhaseCadence(self.overlay_name, phase=TRIAGE_ASSESSOR_PHASE, cadence_hours=self.cadence_hours)
        if self.repo_slugs == () or (not assignees and self.repo_slugs is None):
            return cadence.hold("no owned-repository or operator scope", kind="triage_assessor.held", retry=False)
        trigger, signals = cadence.gate(
            now=timezone.now(), held_kind="triage_assessor.held", not_due_kind="triage_assessor.not_due"
        )
        if trigger is None:
            return signals

        read_errors: list[str] = []
        survivors = self._survivors(assignees, read_errors=read_errors)
        if not survivors:
            if read_errors:
                raise PartialScanError(scanner=self.name, detail="; ".join(read_errors), signals=[])
            return cadence.hold(
                "no unassessed needs-triage issues", kind="triage_assessor.held", retry=False, record_health=False
            )

        task = cadence.queue_task(
            placeholder_issue_url=LoopAnchorScheme.TRIAGE_ASSESSOR.url(self.overlay_name),
            agent_id=f"triage-assessor-{self.overlay_name}",
            execution_reason=self._execution_reason(survivors=survivors, trigger=trigger),
            subject=f"Triage assessment: {self.overlay_name}",
            log_label="TriageAssessorScanner",
        )
        signals = cadence.handover(
            task,
            ScanSignal(
                kind="triage_assessor.queued",
                summary=f"triage-assessor queued for {self.overlay_name} ({len(survivors)} issue(s), {trigger})",
                payload={
                    "overlay": self.overlay_name,
                    "phase": TRIAGE_ASSESSOR_PHASE,
                    "task_id": task.pk if task is not None else None,
                    "issue_count": len(survivors),
                    "trigger": trigger,
                },
            ),
            held_kind="triage_assessor.held",
        )
        if read_errors:
            raise PartialScanError(scanner=self.name, detail="; ".join(read_errors), signals=signals)
        return signals

    def _survivors(self, assignees: tuple[str, ...], *, read_errors: list[str]) -> list[RawAPIDict]:
        """OPEN ``needs-triage`` issues with no existing recommendation, truncated per tick.

        An issue already carrying a :class:`PendingTriageRecommendation` row (in
        any state) is dropped — it has already been assessed and awaits the user's
        decision, so re-queuing it would double-ask. The remainder is bounded to
        ``max_issues_per_tick`` so a queued task's serialized list stays reviewable.
        """
        recommendation_model = _recommendation_model()
        survivors: list[RawAPIDict] = []
        for issue in needs_triage_issues(
            self.host,
            assignees,
            repo_slugs=self.repo_slugs or (),
            by_label=bool(self.repo_slugs),
            read_errors=read_errors,
        ):
            url = _issue_url(issue)
            if not url:
                continue
            if (
                recommendation_model is not None
                and recommendation_model.objects.filter(url_hash=recommendation_model.hash_url(url)).exists()
            ):
                continue
            survivors.append(issue)
            if len(survivors) >= self.max_issues_per_tick:
                break
        return survivors

    @staticmethod
    def _execution_reason(*, survivors: list[RawAPIDict], trigger: str) -> str:
        """Build the dispatcher directive: the ASK-GATE marker + the serialized issue list.

        The ASK-GATE substring is load-bearing — it is the channel the dispatched
        agent reads to know it must RETURN a ``triage_recommendations`` envelope and
        NEVER act. Each ISSUE line is ``<url> | <title> | <labels>`` so the agent has
        the bounded work list embedded (teatree is public — it WebFetches
        each issue page for the full body). Anybody may file an issue, so the list is fenced.
        """
        from teatree.core.intake.untrusted_fence import fenced

        lines = "\n".join(
            f"- {_issue_url(issue)} | {_issue_title(issue)} | {','.join(_issue_labels(issue))}" for issue in survivors
        )
        return (
            f"Periodic needs-triage assessment ({trigger}) | ASK-GATE: do NOT act on any issue — "
            f"assess each ISSUE below (WebFetch the public issue page) and RETURN one "
            f"triage_recommendations item per issue (verdict keep/close/needs_info + rationale). "
            f"The recorder persists each as a PendingTriageRecommendation for user approval; "
            f"nothing is closed/commented without per-item approval.\n"
            f"ISSUES:\n{fenced('issues awaiting triage', lines)}"
        )


def _recommendation_model() -> "type[_PendingTriageRecommendation] | None":
    try:
        return cast("type[_PendingTriageRecommendation]", apps.get_model("core", "PendingTriageRecommendation"))
    except Exception:  # noqa: BLE001 — a probe failure must never break the tick; degrade to no dedup
        return None


__all__ = [
    "TRIAGE_ASSESSOR_PHASE",
    "TriageAssessorScanner",
]
