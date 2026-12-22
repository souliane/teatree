"""Scan PRs awaiting review from the active user.

A listed PR whose reviewed head moved is judged by :class:`ReviewedPrHeadJudge`, the one decision every trigger asks;
one never reviewed is offered once; one whose prior approval was dismissed (invalidated on force-push, re-requested
after a dismissal) is offered again.

The scanner never records a head: only the review-task mint does, so a run whose signals are thrown away
leaves the head unrecorded and the next run offers it again. It writes only ``last_review_state``.
"""

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ClassVar, cast

from django.utils import timezone

from teatree.config.repos_row import RepoAction, allows, projects_allowing
from teatree.core.backend_protocols import CodeHostBackend, PrOpenState, ReviewState
from teatree.core.colleague_actions import COLLEAGUE_PR_REVIEW
from teatree.core.intake.forge_payload import author_of
from teatree.core.modelkit.review_state import reviewed_head
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.overlay_ownership import owns_forge_item
from teatree.core.review.forge_actors import ForgeActors, forge_user_type
from teatree.core.review.review_candidate import should_review_candidate_reasons
from teatree.core.review.review_exclusion import exclusion_reason
from teatree.core.self_forge_identities import MergeRequestAuthor
from teatree.loop.scanners.base import ScanSignal, resolve_identities
from teatree.loop.scanners.pr_payload import head_sha
from teatree.loop.scanners.repository_scope import review_url_admitted
from teatree.loop.scanners.review_intake_offer import offered_to_intake
from teatree.loop.scanners.reviewed_pr_head import ReviewedPrHeadJudge
from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from teatree.core.models import Ticket as _Ticket

    TicketModel = type[_Ticket]
else:
    TicketModel = object


#: The signals the review ledger alone reproduces, so intake can decide them again; a dismissal is read once.
LEDGER_OWED_KINDS = frozenset({"reviewer_pr.new_sha", "reviewer_pr.unreviewed"})


@dataclass(frozen=True, slots=True)
class CacheEntry:
    """One cached observation per PR — head sha and last known review state."""

    sha: str = ""
    state: str = ""


def _ticket_model() -> "TicketModel | None":
    """Return the ``core.Ticket`` model, or ``None`` if Django isn't ready."""
    try:
        from django.apps import apps

        return cast("TicketModel", apps.get_model("core", "Ticket"))
    except Exception:  # noqa: BLE001 — a probe failure must never break the tick; degrade to no signal
        return None


def _persist_review_state(ticket_model: "TicketModel", url: str, state: str) -> None:
    ticket = ticket_model.objects.filter(role="reviewer", issue_url=url).first()
    if ticket is not None:
        ticket.merge_extra(set_keys={"last_review_state": state})


def _read_cache() -> dict[str, CacheEntry]:
    """Build the URL → CacheEntry map from reviewer-role tickets."""
    ticket_model = _ticket_model()
    if ticket_model is None:
        return {}
    result: dict[str, CacheEntry] = {}
    rows = ticket_model.objects.filter(role="reviewer").values_list("issue_url", "extra")
    for url, extra in rows:
        if not isinstance(url, str) or not url:
            continue
        if not isinstance(extra, dict):
            continue
        state = extra.get("last_review_state", "")
        result[url] = CacheEntry(sha=reviewed_head(extra), state=state if isinstance(state, str) else "")
    return result


def _pr_url(pr: RawAPIDict) -> str:
    for name in ("web_url", "html_url"):
        value = pr.get(name)
        if isinstance(value, str):
            return value
    return ""


def _orphaned_task_signals(
    ticket_model: "TicketModel | None",
    scanned_urls: set[str],
    host: CodeHostBackend,
    overlay: str = "",
) -> list[ScanSignal]:
    """Emit ``reviewer_pr.task_orphaned`` for a PENDING reviewing task no review is owed on.

    Scenario the sweep handles: scanner sees an open MR on tick #1 →
    persistence creates ``Ticket(role=reviewer)`` + ``Task(phase=reviewing,
    status=PENDING)``. The MR is merged/closed externally before the slot
    processes the task. The PENDING task would otherwise linger forever and
    dispatch a reviewer sub-agent for nothing.

    **Only a PENDING task is a candidate.** A CLAIMED one is a run in
    flight; the claim sweeps own it, and a dead claim they return to PENDING
    is reaped on the next tick.

    **A settled state that admits no review is local proof.** A
    reviewer ticket in PR_OPENED/MERGED/DELIVERED/IGNORED is owed nothing
    whatever the forge says — a self-authored MR the user already concluded
    on legitimately stays OPEN — so it is reaped without a forge read.
    ``review_delivered`` admits a re-review by the same ``Ticket.admits_review``
    the mint's ``reviewer_dispatch_decline`` reads, so it takes the
    forge check below like any live ticket.

    **The forge-state decision is state-authoritative, not absence-based.**
    Absence from ``scanned_urls`` is NOT proof the PR closed:
    ``scanned_urls`` only holds PRs returned by
    ``list_review_requested_prs`` (a reviewer-*assignment* filter). A
    Slack-review-request MR that never got a forge reviewer assignment is
    permanently absent from that scan while still fully OPEN — reaping it
    on absence alone silently drops a live review obligation. So a
    candidate (reviewer-role ticket with a PENDING reviewing task whose
    URL is absent from the scan) is reaped ONLY when
    ``host.get_pr_open_state`` confirms the PR is genuinely ``MERGED`` or
    ``CLOSED``. ``OPEN`` and ``UNKNOWN`` (auth error, network, unparsable
    URL, draft, anything ambiguous) both skip — fail open, never reap on
    doubt.

    The scanner runs once per (overlay, code-host) pair in ``tick.py``, so
    the orphan sweep must be scoped to the scanner's own overlay — otherwise
    one overlay's scanner pass would sweep another overlay's reviewer-role
    tickets too, silently completing legitimate cross-host review tasks
    because their URLs aren't in this scan's ``scanned_urls``. When
    *overlay* is non-empty we restrict the candidate query to that overlay;
    when empty (the fallback single-overlay path with no tag), the legacy
    unscoped behaviour is preserved.
    """
    if ticket_model is None:
        return []
    # Local import to keep the Django dependency lazy (mirrors _ticket_model).
    from teatree.core.models.task import Task

    open_statuses = Task.Status.active()
    candidates = ticket_model.objects.filter(
        role="reviewer",
        tasks__phase="reviewing",
        tasks__status=Task.Status.PENDING,
    )
    if overlay:
        candidates = candidates.filter(overlay=overlay)
    candidates = candidates.exclude(issue_url="").exclude(issue_url__in=scanned_urls).distinct()
    # One query for the whole sweep — this walks every reviewer ticket per tick,
    # so the armed check must not become a per-ticket round trip.
    # A POSITIVE filter, so all three conditions bind to the same joined task row.
    # `.exclude(tasks__auto_review_dispatches__isnull=True)` reads like the same
    # thing but compiles to an UNCORRELATED `NOT EXISTS` over every task on the
    # ticket in any phase — it means "every task is armed", so one ordinary
    # sibling task empties this set and the local-proof branch reaps the armed
    # review again.
    armed_ticket_ids = set(
        ticket_model.objects.filter(
            tasks__phase="reviewing",
            tasks__status__in=open_statuses,
            tasks__auto_review_dispatches__isnull=False,
        ).values_list("pk", flat=True)
    )
    signals: list[ScanSignal] = []
    for ticket in candidates:
        # An armed review is deliberate, so only the forge's MERGED/CLOSED ends it.
        if ticket.is_settled and not ticket.admits_review() and ticket.pk not in armed_ticket_ids:
            signals.append(_orphan_signal(ticket, f"ticket {ticket.state} admits no review"))
            continue
        try:
            state = host.get_pr_open_state(pr_url=ticket.issue_url)
        except Exception:
            logger.exception("ReviewerPrsScanner failed to get PR state for %s", ticket.issue_url)
            continue
        if state not in {PrOpenState.MERGED, PrOpenState.CLOSED}:
            # OPEN → live review still owed; UNKNOWN → fail open. Never reap.
            continue
        signals.append(_orphan_signal(ticket, f"PR {state.value}"))
    return signals


def _orphan_signal(ticket: "_Ticket", reason: str) -> ScanSignal:
    """One ``reviewer_pr.task_orphaned`` signal carrying the ground it was reaped on.

    The sweep reaps on two non-interchangeable grounds — a settled state that
    admits no review and forge state MERGED/CLOSED. ``reason``
    travels in the payload so the handler logs the one actually used: a local
    reap on a still-OPEN PR is correct, and crediting it to the forge proof
    reads as a forge bug.
    """
    return ScanSignal(
        kind="reviewer_pr.task_orphaned",
        summary=f"No review owed ({reason}), closing the reviewing task: {ticket.issue_url}",
        payload={"url": ticket.issue_url, "ticket_id": ticket.pk, "reason": reason},
    )


def _is_dismissed_from_approved(previous: str, current: ReviewState) -> bool:
    """Did the reviewer's prior APPROVED status get invalidated?

    A dismissal is any transition from a recorded ``approved`` state to a
    state where the approval no longer counts: ``DISMISSED`` (explicit) or
    ``PENDING`` (re-requested / dropped on force-push).
    """
    return previous == ReviewState.APPROVED.value and current in {ReviewState.DISMISSED, ReviewState.PENDING}


@dataclass(frozen=True, slots=True)
class IntakeDecision:
    """What one listed merge request brings: its signals, and whether the orphan sweep must keep its task."""

    signals: list[ScanSignal]
    listed: bool


@dataclass(frozen=True, slots=True)
class _Pass:
    login: str
    reviewers: tuple[str, ...]
    cache: dict[str, CacheEntry]
    ticket_model: "TicketModel | None"


@dataclass(slots=True)
class ReviewerPrsScanner:
    """Lists PRs where the active user is a requested reviewer.

    Emits ``reviewer_pr.new_sha`` for a PR whose head moved past the reviewed one, as
    :class:`ReviewedPrHeadJudge` decides it; ``reviewer_pr.unreviewed`` for
    first-time observations; ``reviewer_pr.approval_dismissed`` when the
    reviewer's prior approval was dropped (forge invalidated it on
    force-push, or the author re-requested review after a dismissal).

    ``identities`` opts the scanner into a multi-alias union query so a
    user with more than one identity on the same forge sees every PR
    where any alias is a requested reviewer. Per-alias dedup-by-url keeps
    a PR that hits two queries from being scanned twice. Empty falls back
    to ``host.current_user()``.

    ``overlay_name`` scopes the orphan-task sweep to reviewer-role tickets
    belonging to this overlay. Required when running side-by-side scanners
    for multiple overlays/hosts in one tick — one overlay's scanner must not
    sweep another's reviewer tickets.

    ``allowed_url_prefixes`` gates emission to PRs whose URL starts with one
    of the listed prefixes — the per-overlay analogue of ``overlay_name``
    for PR-event signals. Empty tuple preserves legacy behaviour.

    ``competing_url_prefixes`` carries the URL-prefix claims of OTHER
    registered overlays. When a PR's URL is claimed by both this
    overlay and another, the most-specific claim wins so a dogfooding
    overlay that lists a sibling's repo path does not steal the sibling's
    reviewer-role PRs from its own zone.

    ``review_unasked`` adds the open PRs of declared repositories whether or not they name a reviewer, drafts and
    bot-authored ones left out; they meet the same skip conditions. One owed a review is stored as a polled row
    (``review_intake_offer``) for ``REVIEW_INTAKE`` to mint, again each pass until a review is.
    """

    host: CodeHostBackend
    identities: tuple[str, ...] = field(default_factory=tuple)
    overlay_name: str = ""
    allowed_url_prefixes: tuple[str, ...] = field(default_factory=tuple)
    competing_url_prefixes: tuple[str, ...] = field(default_factory=tuple)
    colleague_action: ClassVar[str] = COLLEAGUE_PR_REVIEW
    name: str = "reviewer_prs"

    def _context(self) -> _Pass:
        login = MergeRequestAuthor.our_login(self.host)
        reviewers = resolve_identities(self.host, self.identities, login=login)
        return _Pass(login, reviewers, _read_cache(), _ticket_model())

    def scan(self) -> list[ScanSignal]:
        context = self._context()
        if not context.reviewers:
            return []
        offered_at = timezone.now().isoformat()
        signals: list[ScanSignal] = []
        scanned_urls: set[str] = set()
        for pr, reviewed_unasked in self._collect_unique_prs(context.reviewers):
            try:
                decision = self.decide(pr, context)
                owed = decision.listed and any(signal.kind in LEDGER_OWED_KINDS for signal in decision.signals)
                taken_by_intake = owed and reviewed_unasked and offered_to_intake(self.host, pr, offered_at)
            except Exception:
                logger.exception("ReviewerPrsScanner failed on PR %s", _pr_url(pr))
                continue
            if not taken_by_intake:
                signals.extend(decision.signals)
            if decision.listed:
                scanned_urls.add(_pr_url(pr))
        signals.extend(_orphaned_task_signals(context.ticket_model, scanned_urls, self.host, self.overlay_name))
        return signals

    def decide(self, pr: RawAPIDict, context: _Pass | None = None) -> IntakeDecision:
        """The review decision for one merge request, the one the poll and a merge request delivery both run."""
        url = _pr_url(pr)
        if not url or not self._url_allowed(url):
            return IntakeDecision([], listed=False)
        if context is None:
            context = self._context()
        if not context.reviewers:
            return IntakeDecision([], listed=False)
        if reason := exclusion_reason(get_all_overlays().get(self.overlay_name), url, pr, host=self.host):
            logger.info("reviewer_prs leaves %s alone: %s", url, reason)
            return IntakeDecision([], listed=False)
        primary_reviewer = context.reviewers[0]
        # The 4 review-candidate skip-conditions
        # belong on the colleague-MR review-sweep path — exactly this decision.
        # ``list_review_requested_prs`` can return MRs the agent must not
        # dispatch ``t3:reviewer`` on (self-authored, self-approved,
        # self-noted, or already merged/closed); filter them here BEFORE
        # adding the URL to ``scanned_urls`` so the orphan-task sweep
        # still reaps the corresponding ticket via ``get_pr_open_state``
        # when the MR is genuinely merged/closed. The full identity set
        # (not just the primary alias) is matched so an MR authored under
        # any of the user's forge aliases is recognised as own
        # work.
        reasons = should_review_candidate_reasons(pr, current_user=context.login, self_identities=self.identities)
        if (
            set(reasons) <= {"has_self_note", "already_approved_by_self"}
            and (moved := self._moved_head_signals(url, pr)) is not None
        ):
            return IntakeDecision(moved, listed=True)
        if reasons:
            # A reviewing task already created for a self-authored
            # OPEN MR (before this gate, or via another path) lingers
            # forever — the orphan sweep only reaps MERGED/CLOSED PRs.
            # Emit a reconciliation signal so the queue self-heals on the
            # next tick. Other skip reasons (already-approved, merged,
            # broadcast-reacted) are handled by the existing orphan sweep
            # or are genuinely review-engaged, so only ``author_is_self``
            # drives reconciliation here.
            reconcile = (
                self._self_authored_reconcile_signals(url, context.ticket_model) if "author_is_self" in reasons else []
            )
            return IntakeDecision(reconcile, listed=False)
        signals = self._signals_for_pr(pr, url, context.cache, context.ticket_model, primary_reviewer)
        return IntakeDecision(signals, listed=True)

    def delivered_signals(self, pr: RawAPIDict) -> list[ScanSignal]:
        """The signals a merge request delivery brings, tagged with the overlay the poll tags its own with."""
        return [
            ScanSignal(kind=s.kind, summary=s.summary, payload={**s.payload, "overlay": self.overlay_name})
            for s in self.decide(pr).signals
        ]

    @staticmethod
    def reviews_unrequested(repo: str, *, forge: str = "gitlab") -> bool:
        return allows(repo, RepoAction.REVIEW_UNASKED, forge=forge)

    def open_unrequested(self, repo: str, url: str) -> RawAPIDict | None:
        """The open, ready merge request at *url* of a repository reviewed unasked, read from the forge now."""
        return next((pr for pr in self._unrequested_prs_of(repo) if _pr_url(pr) == url), None)

    def _self_authored_reconcile_signals(
        self,
        url: str,
        ticket_model: "TicketModel | None",
    ) -> list[ScanSignal]:
        """Emit ``reviewer_pr.task_self_authored`` for an open reviewing task on a self-authored MR.

        A reviewer-role ticket carrying a non-terminal ``reviewing`` task
        whose MR the user authored is wrong — own MRs route to coder/
        debugger + a colleague review-request, never a ``t3:reviewer``
        sub-agent. The mechanical handler completes the task so it is never
        dispatched.

        A task the auto-review dispatch armed is exempt: on a solo
        overlay the agent cold-reviewer IS the checker, so that task is the
        only route to a merge, not a stray.
        """
        if ticket_model is None or not url:
            return []
        from teatree.core.models.task import Task

        strays = Task.objects.filter(phase="reviewing", status__in=Task.Status.active()).not_auto_review_armed()
        candidates = ticket_model.objects.filter(
            role="reviewer",
            issue_url=url,
            tasks__in=strays,
        )
        if self.overlay_name:
            candidates = candidates.filter(overlay=self.overlay_name)
        return [
            ScanSignal(
                kind="reviewer_pr.task_self_authored",
                summary=f"Reviewing task closed (self-authored MR): {url}",
                payload={"url": url, "ticket_id": ticket.pk},
            )
            for ticket in candidates.distinct()
        ]

    def _signals_for_pr(
        self,
        pr: RawAPIDict,
        url: str,
        cache: dict[str, CacheEntry],
        ticket_model: "TicketModel | None",
        primary_reviewer: str,
    ) -> list[ScanSignal]:
        """Emit the review signals (new_sha / unreviewed / approval_dismissed) for one PR."""
        head = head_sha(pr)
        previous = cache.get(url, CacheEntry())
        if not previous.sha:
            return [
                ScanSignal(
                    kind="reviewer_pr.unreviewed",
                    summary=f"Review needed: {url}",
                    payload={"url": url, "head_sha": head, "previous_sha": "", "raw": pr},
                ),
            ]
        # Query review state under one canonical alias — the cache tracks one
        # entry per URL, so a per-alias query would just race the persist
        # back to itself.
        current = self.host.get_review_state(pr_url=url, reviewer=primary_reviewer)
        signals: list[ScanSignal] = []
        if _is_dismissed_from_approved(previous.state, current):
            signals.append(
                ScanSignal(
                    kind="reviewer_pr.approval_dismissed",
                    summary=f"Approval dismissed: {url}",
                    payload={
                        "url": url,
                        "head_sha": head,
                        "previous_state": previous.state,
                        "current_state": current.value,
                        "invalidates_discharge": True,
                        "raw": pr,
                    },
                ),
            )
        if current.value != previous.state and ticket_model is not None:
            _persist_review_state(ticket_model, url, current.value)
        return signals

    def _moved_head_signals(self, url: str, pr: RawAPIDict) -> list[ScanSignal] | None:
        """The judge's signals once a reviewed head of *url* moved, else ``None``."""
        judge = ReviewedPrHeadJudge(
            self.host, self.overlay_name, self.allowed_url_prefixes, self.competing_url_prefixes
        )
        if not any(judge.moved(ticket, head_sha(pr)) for ticket in judge.reviewed(url)):
            return None
        judged = (judge.judge(ticket, listed=pr) for ticket in judge.owned(url))
        return [signal for signal in judged if signal is not None]

    def _url_allowed(self, url: str) -> bool:
        return review_url_admitted(url, self.allowed_url_prefixes, self.competing_url_prefixes)

    def _collect_unique_prs(self, reviewers: tuple[str, ...]) -> list[tuple[RawAPIDict, bool]]:
        """Review-requested PRs across *reviewers*, then the unrequested repos' PRs, by URL; True marks the latter."""
        seen_urls: set[str] = set()
        prs: list[tuple[RawAPIDict, bool]] = []
        for reviewer in reviewers:
            try:
                fetched = self.host.list_review_requested_prs(reviewer=reviewer)
            except Exception:
                logger.warning("list_review_requested_prs failed for %s — skipping", reviewer, exc_info=True)
                continue
            prs.extend((pr, False) for pr in fetched if _first_sighting(pr, seen_urls))
        prs.extend((pr, True) for pr in self._unrequested_prs() if _first_sighting(pr, seen_urls))
        return prs

    def _unrequested_prs(self) -> list[RawAPIDict]:
        forge = getattr(self.host, "forge", "gitlab")
        projects = projects_allowing(RepoAction.REVIEW_UNASKED, forge=forge)
        return [pr for repo in sorted(projects) for pr in self._unrequested_prs_of(repo)]

    def _unrequested_prs_of(self, repo: str) -> list[RawAPIDict]:
        try:
            fetched = self.host.list_prs(repo=repo, state="open")
        except Exception:
            logger.warning("list_prs failed for %s — skipping", repo, exc_info=True)
            return []
        return [pr for pr in fetched if not pr.get("draft") and not _automation_authored(pr) and owns_forge_item(pr)]


def _automation_authored(pr: RawAPIDict) -> bool:
    return ForgeActors.for_url(_pr_url(pr)).is_automation(author_of(pr), user_type=forge_user_type(pr))


def _first_sighting(pr: RawAPIDict, seen_urls: set[str]) -> bool:
    url = _pr_url(pr)
    if url and url in seen_urls:
        return False
    if url:
        seen_urls.add(url)
    return True
