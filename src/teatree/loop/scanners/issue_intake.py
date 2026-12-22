"""The ONE issue-intake scanner: it takes the issues assigned to the factory identity alone, in board order.

Discovery on the factory's overlay is one query for every issue assigned to the account the forge token signs in as, in
any project, so the factory never even fetches an issue nobody assigned to it; an issue whose project no declared
repository or tracker names is skipped with a log line and no card. The verdict is
:func:`~teatree.core.intake.factory_admission.decide_issue_intake`, and the order is
:mod:`~teatree.core.intake.queue_order`. The assignment is the start approval, so a claim raises no question.

An UMBRELLA/epic row is declined outright: an epic's scope is unbounded, so it would hold a bounded in-flight
slot with no state of the world that ends the claim.

Claims go through the cross-instance fleet claim ref, so a re-tick or a concurrent overlay never double-dispatches.

A decided candidate never leaves the scan set: an issue that already has work is re-fetched and re-judged every tick,
so the prefix of already-decided issues grows without bound. Under a fixed scan budget a walk could end inside that
prefix, before the frontier where the still-claimable issues live. Two things keep the frontier reachable: the
per-tick :class:`~teatree.loop.scanners.forge_readback.ReadbackIndex`, which makes re-deciding a decided issue a
bucket lookup rather than a scan of every PR, and a resume CURSOR whose cycle history tracks discovery separately from
retries of deferred admissions.

Every admissible candidate the budget or the governor stopped us from claiming is recorded in
:class:`UnclaimedIntakeCandidate`, because intake's own decision is per-tick and log-only: without the ledger a
passed-over issue is indistinguishable from one that was never filed. GitLab requires a complete board snapshot.
Other backends can process visible issues from a partial read and retain unseen waits until a complete scan.
"""

import logging
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, cast

from django.apps import apps
from django.utils import timezone

from teatree.auto_tickets import AutoSource, can_auto_create
from teatree.core import overlay_loader
from teatree.core.backend_protocols import CodeHostBackend, RelatedRequestReader
from teatree.core.fleet import wire
from teatree.core.intake.factory_admission import (
    IntakeLabelPolicy,
    IntakeVerdict,
    SuppliedFacts,
    assigned_alone_to,
    decide_issue_intake,
)
from teatree.core.intake.forge_payload import author_of, body_of, created_at_of, web_url_of
from teatree.core.intake.label_admission import payload_labels
from teatree.core.intake.queue_order import DueDate
from teatree.core.intake.umbrella import umbrella_reason
from teatree.core.models import ImplementedIssueMarker, WaitingCandidate
from teatree.core.overlay_repos import intake_assignee_scope
from teatree.core.work_lease import WorkIdentity, foreign_work_holder
from teatree.instance_id import instance_id
from teatree.loop.scanners.base import ScannerError, ScannerErrorClass, ScanSignal, resolve_identities
from teatree.loop.scanners.forge_readback import (
    ReadbackIndex,
    build_readback_index,
    fetch_merged_prs,
    fetch_open_prs,
    issue_number,
)
from teatree.loop.scanners.issue_intake_walk import IntakeWalk
from teatree.types import RawAPIDict
from teatree.utils.url_slug import issue_url_forms
from teatree.visibility import stealth

if TYPE_CHECKING:
    from collections.abc import Callable

    from teatree.core.models.ticket import Ticket

logger = logging.getLogger(__name__)

ISSUE_INTAKE_PASS_BUDGET_SECONDS = 45.0


@dataclass(frozen=True, slots=True)
class IntakeDecision:
    url: str
    title: str
    verdict: IntakeVerdict
    reason: str = ""
    refused_by_overlay: bool = False

    @property
    def taken(self) -> bool:
        return self.verdict.acts and not self.refused_by_overlay

    @property
    def outcome(self) -> str:
        return "refused_by_overlay" if self.refused_by_overlay else self.verdict.value


@dataclass(frozen=True, slots=True)
class _TickContext:
    """The per-tick facts every candidate is decided against."""

    tracked: frozenset[str]
    readback: ReadbackIndex
    factory_identities: tuple[str, ...]


def _issue_title(issue: RawAPIDict) -> str:
    title = issue.get("title")
    return title if isinstance(title, str) else ""


@dataclass(slots=True)
class IssueIntakeScanner:
    """Discover and claim the open issues assigned to the factory identity alone.

    ``identities`` is the OPERATOR's own handle set. It scopes the read-back's PR queries, because the PR implementing
    an issue is authored by the operator whoever filed the issue; it admits nothing.

    ``exclude_labels`` is the overlay's denylist (``OverlayConfig.exclude_labels``) — the exclude rule of the decision
    table. It holds an issue whoever filed it, so it is the operator's reservation surface against the factory.
    """

    host: CodeHostBackend
    overlay_name: str = ""
    #: Labels marking an umbrella/epic parent — the umbrella rule's operator-maintained half,
    #: resolved from ``umbrella_issue_labels``. Empty is the honest "none configured",
    #: not a stand-in for the shipped set: the structural half needs no configuration,
    #: so an empty set still declines an unlabelled epic.
    umbrella_labels: frozenset[str] = frozenset()
    identities: tuple[str, ...] = field(default_factory=tuple)
    #: The configured bot accounts an assignment names the factory by; never the calling user's own login.
    factory_identities: tuple[str, ...] = field(default_factory=tuple)
    exclude_labels: tuple[str, ...] = field(default_factory=tuple)
    #: The selected repo slugs (``owner/name``). Every discovery query is
    #: scoped to them. Empty is an error on GitLab, which refuses a global search.
    repo_slugs: tuple[str, ...] = field(default_factory=tuple)
    name: str = "issue_intake"
    readback_enabled: bool = True
    #: The single-ticket in-flight budget; 0 means uncapped.
    max_concurrent: int = 0
    #: When False this tick claims nothing new. It still HEARTBEATS in-flight fleet
    #: claims (one would otherwise expire mid-dispatch) and still runs discovery, so
    #: the queue an unclaimable tick is sitting on is recorded rather than unseen —
    #: the full-budget tick is exactly when a starved issue needs a witness.
    can_claim: bool = True
    #: The scanner's OWN deadline for the candidate walk. Deliberately below the scan
    #: phase's pool deadline: past that one the thread is abandoned rather than stopped,
    #: so it keeps mutating rows after the tick ended and records no resume point.
    pass_budget_seconds: float = ISSUE_INTAKE_PASS_BUDGET_SECONDS
    #: Injected for tests — the real clock is what bounds the walk in production.
    monotonic: "Callable[[], float]" = time.monotonic

    def scan(self) -> list[ScanSignal]:
        wire.heartbeat_inflight_claims(self.overlay_name)
        IntakeWalk.begin(self.overlay_name)
        factory_identities, progress = self._discover()
        if not progress.candidates:
            progress.finish([], [], set())
            return []
        return self._scan_candidates(factory_identities, progress)

    def _scan_candidates(self, factory_identities: tuple[str, ...], progress: IntakeWalk) -> list[ScanSignal]:
        context = self._tick_context(factory_identities)
        signals: list[ScanSignal] = []
        waiting: list[WaitingCandidate] = []
        admitted = 0
        claiming = context.readback.complete and self.can_claim and can_auto_create(AutoSource.INTAKE)
        held_by = "none" if claiming else "disabled or awaiting forge listings"
        walk = progress.remaining(retry_deferred=self.can_claim)
        decided_urls: set[str] = set()
        examined: list[RawAPIDict] = []
        for position, issue in enumerate(walk):
            url = web_url_of(issue)
            if progress.out_of_time(examined, url, self.monotonic, self.pass_budget_seconds):
                progress.report_incomplete(walk, position)
                break
            progress.checkpoint_if_due(examined, waiting, decided_urls)
            if url in progress.examined:
                if claiming and (reason := self._hold()):
                    claiming, held_by = False, reason
                if not claiming:
                    continue
            examined.append(issue)
            try:
                verdict = self._admits(issue, url, context=context)
                decided_urls.add(url)
                if verdict is None:
                    continue
                admitted += 1
                if claiming and (reason := self._hold()):
                    claiming, held_by = False, reason
                if claiming:
                    self._append_claim(issue, url, verdict, signals)
                    continue
            except Exception:
                decided_urls.discard(url)
                logger.exception("IssueIntakeScanner failed on issue %s", url)
                continue
            waiting.append(
                WaitingCandidate(issue_url=url, title=_issue_title(issue), issue_created_at=created_at_of(issue)),
            )
        progress.finish(examined, waiting, decided_urls)
        logger.info(
            "IssueIntakeScanner tick %s: admitted=%d claimed=%d deferred=%d held_by=%s",
            self.overlay_name,
            admitted,
            len(signals),
            admitted - len(signals),
            held_by,
        )
        return signals

    def _readback_index(self, operators: tuple[str, ...]) -> ReadbackIndex:
        """The tick's PR corpus, bucketed once so a candidate reads only what could cite it."""
        if not self.readback_enabled:
            return build_readback_index([], [])
        opened = fetch_open_prs(self.host, authors=operators)
        merged = fetch_merged_prs(self.host, authors=operators)
        return build_readback_index(
            opened.rows,
            merged.rows,
            complete=opened.complete and not merged.failed,
            truncated=merged.truncated,
            related=self.host.list_issue_related_prs if isinstance(self.host, RelatedRequestReader) else None,
        )

    def _label_policy(self) -> IntakeLabelPolicy:
        """The overlay's two configured label sets, as the ONE value the table reads."""
        return IntakeLabelPolicy(exclude=frozenset(self.exclude_labels), umbrella=self.umbrella_labels)

    def preview(self) -> list["IntakeDecision"]:
        """What a tick would decide for every issue assigned to the factory, with nothing claimed or recorded."""
        identities, issues, _complete = self._assigned()
        context = self._tick_context(identities)
        return [self._judge(issue, web_url_of(issue), context=context) for issue in issues]

    def _tick_context(self, factory_identities: tuple[str, ...]) -> "_TickContext":
        return _TickContext(
            tracked=self._tracked_issue_urls(),
            readback=self._readback_index(resolve_identities(self.host, self.identities)),
            factory_identities=factory_identities,
        )

    def _admits(self, issue: RawAPIDict, url: str, *, context: "_TickContext") -> "IntakeVerdict | None":
        """The admitting verdict for *issue*, or ``None`` when the table or the overlay refuses it."""
        decision = self._judge(issue, url, context=context)
        if decision.taken:
            return decision.verdict
        logger.info(
            "IssueIntakeScanner %s %s (author %r)%s",
            decision.outcome,
            url,
            author_of(issue),
            f": {decision.reason}" if decision.reason else "",
        )
        return None

    def _judge(self, issue: RawAPIDict, url: str, *, context: "_TickContext") -> "IntakeDecision":
        """Decide only: the claim is a separate step, so a candidate can be judged on a tick with no budget to act.

        The "work exists" fact is the union of the local ticket ledger and the forge
        read-back, so a cross-instance PR that already cites the issue is seen even
        though no local row exists.
        """
        in_flight = bool(url) and not context.tracked.isdisjoint(issue_url_forms(url))
        work_exists = in_flight
        detail = ""
        if not work_exists and self.readback_enabled:
            hit = context.readback.hit_for(issue_url=url, ticket_number=issue_number(url))
            if hit is not None:
                work_exists = True
                detail = f"{hit.reason} ({hit.evidence_url})"
        verdict = decide_issue_intake(
            issue,
            supplied=SuppliedFacts(
                work_exists=work_exists,
                assigned_to_factory=assigned_alone_to(issue, context.factory_identities),
            ),
            label_policy=self._label_policy(),
        )
        decided = IntakeDecision(url=url, title=_issue_title(issue), verdict=verdict)
        # A ticket in flight is still put to the overlay: a second loop's label on its issue is its admins' card.
        if (verdict.acts or (in_flight and verdict is IntakeVerdict.IGNORE_WORK_EXISTS)) and context.readback.complete:
            named_overlay = overlay_loader.get_all_overlays().get(self.overlay_name)
            intake_refusal = named_overlay.intake_refusal if named_overlay else None
            if intake_refusal is not None and (refusal := intake_refusal(issue)):
                return replace(decided, reason=refusal, refused_by_overlay=True)
        if verdict is IntakeVerdict.IGNORE_UMBRELLA:
            # An enum member cannot carry a per-issue reason, and a decline with no account of itself is unseen.
            detail = umbrella_reason(
                body=body_of(issue),
                labels=payload_labels(issue),
                umbrella_labels=self.umbrella_labels,
            )
        return decided if verdict.acts else replace(decided, reason=detail)

    def _assigned(self) -> tuple[tuple[str, ...], list[RawAPIDict], bool]:
        """The factory's identities, the issues assigned to them in board order, and whether the listing is complete."""
        from teatree.loop.scanners.issue_intake_discovery import IntakeDiscovery

        identities, slugs = self._factory_scope()
        issues, complete = IntakeDiscovery(self.host, identities, slugs, self.name, overlay=self.overlay_name).read()
        return identities, issues, complete

    def _discover(self) -> tuple[tuple[str, ...], IntakeWalk]:
        identities, issues, complete = self._assigned()
        return identities, IntakeWalk(self.overlay_name, issues, discovery_complete=complete)

    def _factory_scope(self) -> tuple[tuple[str, ...], tuple[str, ...] | None]:
        """The factory identities assigned issues may name, and the repos they are listed in (``None``: every one)."""
        named_overlay = overlay_loader.get_all_overlays().get(self.overlay_name)
        identities, slugs = intake_assignee_scope(named_overlay, fallback=(self.factory_identities, self.repo_slugs))
        if not identities:
            detail = "no factory bot account is configured (self_forge_identities), so nothing can be assigned to it"
            raise ScannerError(scanner=self.name, error_class=ScannerErrorClass.UNKNOWN, detail=detail)
        return identities, slugs

    def _append_claim(
        self,
        issue: RawAPIDict,
        url: str,
        verdict: "IntakeVerdict",
        signals: list[ScanSignal],
    ) -> None:
        """Claim *issue* and append its signal; a refused claim appends nothing.

        A refusal means an existing marker or a live work lease already holds the issue,
        so it is NOT a waiting candidate — someone is on it. That distinction is why the
        claim attempt is the last step: only a candidate we never tried to claim is one
        the budget passed over.
        """
        if marker := self._claim(url):
            signals.append(self._signal(issue, url, verdict, marker))

    def _signal(
        self, issue: RawAPIDict, url: str, verdict: "IntakeVerdict", marker: ImplementedIssueMarker
    ) -> ScanSignal:
        overdue = DueDate.overdue_since(issue, today=timezone.localdate())
        return ScanSignal(
            kind="issue_intake.admitted",
            summary=f"Admitted for auto-implement: {_issue_title(issue)}"
            + (f" (overdue: due {overdue.isoformat()})" if overdue else ""),
            payload={
                "url": url,
                "raw": issue,
                "overlay": self.overlay_name,
                "author": author_of(issue),
                "verdict": verdict.value,
                "claim_token": marker.dispatch_token,
                # A claim IS an unconditional maker-side kickoff: the shared
                # t3:orchestrator persistence handler creates the Ticket + coding
                # Task only when auto_start is True, so a claimed issue that
                # omitted this flag would strand with no task.
                "auto_start": True,
            },
        )

    def _hold(self) -> str:
        """Why this tick can claim nothing more, or ``""``; one refusal ends claiming, so the hook is asked once."""
        if self._budget_exhausted():
            return "budget"
        return "governor" if self._governor_denied() else ""

    def _budget_exhausted(self) -> bool:
        """True once the live in-flight count has reached ``max_concurrent``.

        Re-read per candidate rather than pre-computed: each successful claim
        records a new in-flight marker, so the live count is the authority.
        """
        hold_hooks = [overlay.intake_holds for overlay in overlay_loader.get_all_overlays().values()]
        intake_holds = next((hook for hook in hold_hooks if hook is not None), None)
        if intake_holds is not None:
            return bool(intake_holds(self.overlay_name, self.max_concurrent))
        if self.max_concurrent <= 0:
            return False
        active = ImplementedIssueMarker.objects.filter(overlay=self.overlay_name).exclude(
            state__in=ImplementedIssueMarker.State.terminal()
        )
        return active.count() >= self.max_concurrent

    @staticmethod
    def _governor_denied() -> bool:
        """True when the admission governor brakes new intake this tick.

        The admitted issue runs on the headless lane the governor protects. A DENY defers new intake with a
        visible log; fail-open (``None``) leaves intake unchanged.

        Asks with no phase, which is the EXPENSIVE class: what intake
        admits is a new coding ticket, so it is braked exactly as it was before
        the cheap-phase exemption existed.
        """
        from teatree.core.agent_admission import agent_admission_denied_reason

        reason = agent_admission_denied_reason()
        if reason is not None:
            logger.info("IssueIntakeScanner deferring new intake: governor DENIED admission: %s", reason)
        return reason is not None

    def _claim(self, url: str) -> ImplementedIssueMarker | None:
        """Claim *url*, cross-instance mutex first.

        ``None`` from the fleet acquire — a live rival holds it, or the ref infra is
        unreachable and the acquire failed safe — skips this issue.

        A live BRANCH/PR work lease on this issue also yields ``None``:
        an interactive session that opened the PR by hand outside the lifecycle
        holds a lease the loop can now see, so the loop DEFERS instead of pushing
        divergent commits to the same branch. The deferral lapses with the lease's
        TTL, so a session that walked away never wedges the loop.

        In stealth no claim ref is pushed: a personal instance is its person's only one, so its marker row is the claim.
        """
        holder = foreign_work_holder(WorkIdentity(issue_url=url), owner=instance_id())
        if holder:
            logger.info("Deferring the claim of %s: %r holds its branch/PR work lease.", url, holder)
            return None
        if stealth():
            return ImplementedIssueMarker.objects.claim(url, self.overlay_name)
        claim = wire.acquire_issue_claim(url)
        if claim is None:
            return None
        return ImplementedIssueMarker.objects.cache_from_fleet_claim(
            url,
            self.overlay_name,
            claim_ref_sha=claim.sha,
            claimed_by_instance=claim.instance_id,
            claim_lineage=claim.lineage,
        )

    def _tracked_issue_urls(self) -> frozenset[str]:
        """Issue URLs a ticket already owns — the work-exists rule's local half.

        Ownership is :meth:`Ticket.issue_owning_states` (every state but IGNORED), the
        SSOT rather than a second hand-maintained list — the list this replaced omitted
        PLAN_RECORDED and DELIVERED, so a parked ticket's issue was re-admitted every tick.

        Fails SAFE to empty: a DB-blocked harness degrades to "no local work known",
        and the forge read-back plus the TOCTOU-safe marker claim still guard against
        a double dispatch.
        """
        try:
            ticket_model = cast("type[Ticket]", apps.get_model("core", "Ticket"))
            qs = ticket_model.objects.filter(state__in=ticket_model.issue_owning_states())
            if self.overlay_name:
                qs = qs.filter(overlay=self.overlay_name)
            return frozenset(url for url in qs.values_list("issue_url", flat=True) if url)
        except Exception:
            logger.exception("IssueIntakeScanner could not read the ticket ledger — degrading to empty")
            return frozenset()
