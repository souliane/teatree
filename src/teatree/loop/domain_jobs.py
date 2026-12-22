"""Per-overlay domain job slices + the domain dispatch table.

Each ``Domain`` member's job slice, the dispatch dicts, ``jobs_for_domain`` (the
typed seam the mini-loops consume), and the per-tick error/run helpers. Depends
DOWN on ``scanner_factories`` (the scanner constructors) and ``job_identity``.
Carved out of the loop tick fan-out to stay under the module-health LOC cap.
"""

import logging
import time
from collections.abc import Callable

from teatree.core.backend_factory import OverlayBackends, messaging_from_overlay
from teatree.core.backend_protocols import MessagingBackend
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models.scanner_fault import ScannerFault
from teatree.core.notify import NotifyKind, resolve_user_id
from teatree.core.review.mr_triage import RepoOwner
from teatree.loop.colleague_selection import colleague_jobs_selected
from teatree.loop.dispatch import agent_dispatching_kinds
from teatree.loop.domain_optional_scanner_jobs import (
    _arch_review_jobs_for_overlay,
    _followed_job_replay_jobs_for_overlay,
    _housekeeping_jobs_for_overlay,
    _issue_disposition_jobs_for_overlay,
    _issue_implementer_jobs_for_overlay,
    _triage_assessor_jobs_for_overlay,
)
from teatree.loop.domain_ship_jobs import _ship_jobs_for_overlay
from teatree.loop.incoming_event_handling import handle_incoming_event, recheck_approval_checks
from teatree.loop.job_identity import PER_OVERLAY_DOMAINS, Domain, _ScannerJob
from teatree.loop.overlay_followup_jobs import OverlayHookRefusalError, overlay_followup_jobs
from teatree.loop.scanner_error_notice import notify_scanner_error
from teatree.loop.scanner_factories import (
    _fresh_review_posts_scanner_for,
    _mr_triage_scanner_for,
    _review_channel_assignments_scanner_for,
    _reviewed_pr_head_judge_for,
    _reviewer_prs_scanner_for,
    _self_pr_review_scanner_for,
    _slack_broadcasts_scanner_for,
    _task_sweep_scanner_for,
)
from teatree.loop.scanner_factory_config import _user_identity_aliases_for_overlay, _user_slack_id_for_overlay
from teatree.loop.scanners import (
    ActiveTicketsScanner,
    AskUserQuestionReplyScanner,
    DeferredQuestionPosterScanner,
    IncomingEventsScanner,
    OutboundAuditScanner,
    PendingPrDrainScanner,
    PendingTasksScanner,
    PrApprovalScanner,
    QuestionBacklogNagScanner,
    QueuedTaskFreshnessScanner,
    RedCardScanner,
    ReviewDoneAckScanner,
    ReviewNagScanner,
    ReviewRequestMergeReactScanner,
    ReviewRequestResumeScanner,
    ReviewRequestSendScanner,
    ScanSignal,
    SlackMentionsScanner,
    SlackReviewIntentScanner,
    StaleTicketsScanner,
    StuckCheckoutRecheckScanner,
    TicketCompletionScanner,
    TicketDispositionScanner,
    UndeliveredNotifyScanner,
    WaitingDigestScanner,
)
from teatree.loop.scanners.asked_review_heads import AskedReviewHeadScanner
from teatree.loop.scanners.base import PartialScanError, ScannerError
from teatree.loop.scanners.my_prs_ci import BoundedCiEnricher
from teatree.loop.scanners.owner_actions import OwnerActionScanner
from teatree.loop.scanners.review_nag import default_repo_owner
from teatree.loop.scanners.review_nag_mention import IDENTITY_LOOKUP_ERRORS
from teatree.loop.scanners.scan_deadline import current_scan_deadline
from teatree.loop.tick_resolvers import _identity_alias_groups_for_overlay
from teatree.messaging import notify_with_fallback

logger = logging.getLogger(__name__)

TASK_SWEEP_RECHECK_INTERVAL_HOURS = 24


def default_drift_notifier(alert_text: str, idempotency_key: str) -> None:
    """Production drift-notifier: post via the overlay bot, idempotent on key."""
    notify_with_fallback(
        alert_text, kind=NotifyKind.INFO, idempotency_key=idempotency_key, audience=NotifyAudience.ADMIN_ESCALATION
    )


def _global_dispatch_jobs() -> list[_ScannerJob]:
    """The always-on global set ``build_default_jobs`` fans out once per tick."""
    backend = messaging_from_overlay()
    user_id = resolve_user_id()
    from teatree.core.overlay_loader import get_all_overlays

    presence_jobs = [
        _ScannerJob(scanner=scanner, overlay=name)
        for name, overlay in get_all_overlays().items()
        if overlay.dispatch_scanners is not None
        for scanner in overlay.dispatch_scanners.factory_wide()
    ]
    return [
        _ScannerJob(scanner=PendingTasksScanner(), overlay=""),
        _ScannerJob(scanner=IncomingEventsScanner(runner=handle_incoming_event), overlay=""),
        _ScannerJob(scanner=OutboundAuditScanner(notifier=default_drift_notifier), overlay=""),
        _ScannerJob(scanner=OwnerActionScanner(), overlay=""),
        _ScannerJob(scanner=PendingPrDrainScanner(), overlay=""),
        _ScannerJob(scanner=StuckCheckoutRecheckScanner(), overlay=""),
        _ScannerJob(scanner=UndeliveredNotifyScanner(backend=backend, user_id=user_id), overlay=""),
        _ScannerJob(scanner=QuestionBacklogNagScanner(backend=backend, user_id=user_id), overlay=""),
        _ScannerJob(scanner=WaitingDigestScanner(), overlay=""),
        *presence_jobs,
    ]


def _tickets_jobs_for_overlay(backend: OverlayBackends) -> list[_ScannerJob]:
    """Local Ticket-DB scanners + per-host disposition/completion + TODO sweep."""
    tag = backend.name
    jobs: list[_ScannerJob] = [_ScannerJob(scanner=ActiveTicketsScanner(overlay_name=tag), overlay=tag)]
    jobs.append(
        _ScannerJob(
            scanner=StaleTicketsScanner(overlay_name=tag, threshold_days=backend.stale_threshold_days),
            overlay=tag,
        ),
    )
    jobs.extend(_tickets_per_host_jobs(backend, tag))
    task_sweep_scanner = _task_sweep_scanner_for(
        backend,
        recheck_interval_hours=TASK_SWEEP_RECHECK_INTERVAL_HOURS,
    )
    if task_sweep_scanner is not None:
        jobs.append(_ScannerJob(scanner=task_sweep_scanner, overlay=tag))
    if backend.overlay is not None:
        jobs.append(
            _ScannerJob(scanner=QueuedTaskFreshnessScanner(overlay=backend.overlay, overlay_name=tag), overlay=tag)
        )
    return jobs


def _tickets_per_host_jobs(backend: OverlayBackends, tag: str) -> list[_ScannerJob]:
    """Per-host disposition scanner + the once-per-overlay completion scanner."""
    if not backend.hosts:
        return []
    identity_groups = _identity_alias_groups_for_overlay(backend.name, backend)
    jobs: list[_ScannerJob] = []
    ticket_completion_emitted = False
    for code_host in backend.hosts:
        jobs.append(
            _ScannerJob(
                scanner=TicketDispositionScanner(
                    host=code_host,
                    overlay=backend.overlay,
                    ready_labels=backend.ready_labels,
                    overlay_name=tag,
                    identity_alias_groups=identity_groups,
                ),
                overlay=tag,
            ),
        )
        if backend.overlay is not None and not ticket_completion_emitted:
            jobs.append(
                _ScannerJob(
                    scanner=TicketCompletionScanner(overlay=backend.overlay, overlay_name=tag),
                    overlay=tag,
                ),
            )
            ticket_completion_emitted = True
    return jobs


def _review_jobs_for_overlay(
    backend: OverlayBackends,
    *,
    all_backends: tuple[OverlayBackends, ...],
) -> list[_ScannerJob]:
    """The single review intake: self-authored + colleague PRs → one board."""
    tag = backend.name
    jobs: list[_ScannerJob] = []
    self_pr_scanner = _self_pr_review_scanner_for(backend)
    if self_pr_scanner is not None:
        jobs.append(_ScannerJob(scanner=self_pr_scanner, overlay=tag))
    jobs.extend(
        _ScannerJob(scanner=_reviewer_prs_scanner_for(backend, code_host, all_backends), overlay=tag)
        for code_host in backend.hosts
    )
    colleague_jobs: list[_ScannerJob] = []
    broadcasts_scanner = _slack_broadcasts_scanner_for(backend)
    if broadcasts_scanner is not None:
        colleague_jobs.append(_ScannerJob(scanner=broadcasts_scanner, overlay=tag))
    colleague_jobs.extend(
        _ScannerJob(
            scanner=AskedReviewHeadScanner(_reviewed_pr_head_judge_for(backend, host, all_backends)), overlay=tag
        )
        for host in backend.hosts
    )
    if backend.messaging is not None:
        # The colleague-visible review-DONE ack. Binding it to the reviewer
        # ticket's DELIVERED state (not to an optional ``review record`` CLI
        # call) is what makes a completed review visible to colleagues at all.
        colleague_jobs.append(
            _ScannerJob(
                scanner=ReviewDoneAckScanner(messaging=backend.messaging, overlay_name=tag),
                overlay=tag,
            ),
        )
    return colleague_jobs_selected([*jobs, *colleague_jobs])


def _repo_owner_resolver(backend: OverlayBackends) -> Callable[[str], RepoOwner]:
    """The overlay's repo-ownership answer, or core's when the overlay has no class."""
    overlay = backend.overlay
    if overlay is None:
        return default_repo_owner
    return overlay.repo_owner_for_slug


def _followup_jobs_for_overlay(backend: OverlayBackends) -> list[_ScannerJob]:
    """The colleague-facing review posts (overlay-scoped). Intake is the unified ``issue_intake`` job.

    Each scanner declares the colleague action it performs (``colleague_action``) and is
    selected only when the active preset allows it (:func:`colleague_jobs_selected`).
    Refused at SELECTION rather than at the post: doing the forge reads and then having the
    egress gate discard the result is wasted work, and under a token
    constraint it is exactly the work not worth starting.
    """
    from teatree.core.overlay_loader import get_all_overlays

    tag = backend.name
    named_overlay = get_all_overlays().get(tag)
    posts_own_requests = named_overlay.posts_first_review_requests if named_overlay else None
    owner_identities = _user_identity_aliases_for_overlay(tag)
    jobs: list[_ScannerJob] = []
    if backend.messaging is not None:
        try:
            requester_slack_id = _user_slack_id_for_overlay(tag)
        except (*IDENTITY_LOOKUP_ERRORS, TypeError) as exc:
            logger.warning("Review nag requester id unreadable for %r: %s", tag, exc)
            requester_slack_id = ""
        jobs.extend(
            (
                _ScannerJob(
                    scanner=ReviewNagScanner(
                        messaging=backend.messaging,
                        host=backend.host,
                        identities=owner_identities,
                        requester_slack_id=requester_slack_id,
                        repo_owner=_repo_owner_resolver(backend),
                        overlay_name=tag,
                    ),
                    overlay=tag,
                ),
                _ScannerJob(
                    scanner=ReviewRequestMergeReactScanner(
                        messaging=backend.messaging,
                        host=backend.host,
                        identities=backend.identities,
                        overlay_name=tag,
                    ),
                    overlay=tag,
                ),
                _ScannerJob(
                    scanner=ReviewRequestResumeScanner(
                        messaging=backend.messaging,
                        host=backend.host,
                        identities=owner_identities,
                        requester_slack_id=requester_slack_id,
                        overlay=tag,
                    ),
                    overlay=tag,
                ),
            ),
        )
        triage = _mr_triage_scanner_for(backend, ci_enricher=BoundedCiEnricher())
        if triage is not None and not (posts_own_requests and posts_own_requests()):
            jobs.append(_ScannerJob(scanner=ReviewRequestSendScanner(triage=triage), overlay=tag))
        jobs.extend(overlay_followup_jobs(backend, (job.scanner.name for job in jobs)))
    return colleague_jobs_selected(jobs)


def _inbox_jobs_for_overlay(backend: OverlayBackends) -> list[_ScannerJob]:
    """Inbound Slack scanners (mentions/review-intent/red-card, new review posts), and the followed-job replay."""
    messaging = backend.messaging
    inbound = _inbound_messaging_jobs(messaging, backend.name) if messaging is not None else []
    if handovers := _review_channel_assignments_scanner_for(backend):
        inbound.append(_ScannerJob(scanner=handovers, overlay=backend.name))
    if fresh := _fresh_review_posts_scanner_for(backend):
        inbound.extend(colleague_jobs_selected([_ScannerJob(scanner=fresh, overlay=backend.name)]))
    return [*inbound, *_followed_job_replay_jobs_for_overlay(backend)]


type _OverlayDomainBuilder = Callable[[OverlayBackends], list[_ScannerJob]]


type _UrlAwareDomainBuilder = Callable[..., list[_ScannerJob]]


_URL_AWARE_DOMAIN_BUILDERS: dict[Domain, _UrlAwareDomainBuilder] = {
    Domain.SHIP: _ship_jobs_for_overlay,
    Domain.REVIEW: _review_jobs_for_overlay,
}


_PER_OVERLAY_DOMAIN_BUILDERS: dict[Domain, _OverlayDomainBuilder] = {
    Domain.TICKETS: _tickets_jobs_for_overlay,
    Domain.FOLLOWUP: _followup_jobs_for_overlay,
    Domain.INBOX: _inbox_jobs_for_overlay,
    Domain.ARCH_REVIEW: _arch_review_jobs_for_overlay,
    Domain.HOUSEKEEPING: _housekeeping_jobs_for_overlay,
    Domain.ISSUE_IMPLEMENTER: _issue_implementer_jobs_for_overlay,
    Domain.ISSUE_DISPOSITION: _issue_disposition_jobs_for_overlay,
    Domain.TRIAGE_ASSESSOR: _triage_assessor_jobs_for_overlay,
}


def jobs_for_domain(
    domain: Domain,
    backend: OverlayBackends | None = None,
    *,
    all_backends: tuple[OverlayBackends, ...] = (),
) -> list[_ScannerJob]:
    """Return the scanner-job slice *domain* owns."""
    if domain is Domain.DISPATCH:
        from teatree.core.overlay_loader import get_all_overlays

        idle_jobs = [
            _ScannerJob(scanner=scanner, overlay=name)
            for name, overlay in get_all_overlays().items()
            if overlay.dispatch_scanners is not None
            for scanner in overlay.dispatch_scanners.idle_with_pending()
        ]
        return [*_global_dispatch_jobs(), *idle_jobs]
    if backend is None:
        msg = f"{domain} is a per-overlay domain and requires a backend"
        raise ValueError(msg)
    if domain in _URL_AWARE_DOMAIN_BUILDERS:
        return _URL_AWARE_DOMAIN_BUILDERS[domain](backend, all_backends=all_backends)
    return _PER_OVERLAY_DOMAIN_BUILDERS[domain](backend)


def _jobs_for_overlay_backend(
    backend: OverlayBackends,
    *,
    all_backends: tuple[OverlayBackends, ...] = (),
) -> list[_ScannerJob]:
    """Build every scanner job that fans out for one overlay backend."""
    jobs: list[_ScannerJob] = []
    for domain in PER_OVERLAY_DOMAINS:
        jobs.extend(jobs_for_domain(domain, backend, all_backends=all_backends))
    return jobs


def _record_scanner_fault(label: str, error_class: str, detail: str) -> None:
    try:
        from django.core.exceptions import ImproperlyConfigured

        from teatree.core.overlay_loader import get_all_overlays

        try:
            hooks = (registered.incidents for registered in get_all_overlays().values())
            incidents = next(filter(None, hooks), None)
        except ImproperlyConfigured:
            incidents = None
        if incidents is None:
            ScannerFault.objects.record_failure(label, error_class, detail)
        else:
            incidents.record_scanner_failure(label, error_class, detail)
    except Exception:
        logger.exception("Could not record scanner fault for %s", label)


def _tagged(signals: list[ScanSignal], overlay: str) -> list[ScanSignal]:
    if not overlay:
        return signals
    return [ScanSignal(kind=s.kind, summary=s.summary, payload={**s.payload, "overlay": overlay}) for s in signals]


def _run_job(job: _ScannerJob) -> tuple[str, list[ScanSignal], str]:
    label = job.label
    try:
        signals = list(job.scanner.scan())
        if job.overlay_hook and (forbidden := {signal.kind for signal in signals} & agent_dispatching_kinds()):
            return label, [], f"agent-routed signal kind refused: {', '.join(sorted(forbidden))}"
        signals = _tagged(signals, job.overlay)
    except OverlayHookRefusalError as exc:
        _record_scanner_fault(label, type(exc).__name__, str(exc))
        return label, [], str(exc)
    except ScannerError as exc:
        # Auth / rate-limit / missing-scope / network: surface as a
        # structured error and DM the user once per day per
        # ``(scanner, error_class)`` so a sustained failure does not
        # spam the channel. The dispatcher continues with the
        # other scanners — only THIS scanner is skipped for one tick.
        logger.warning("Scanner %s recoverable error: %s", label, exc)
        _record_scanner_fault(label, exc.error_class.value, exc.detail or str(exc))
        from django.core.exceptions import ImproperlyConfigured

        from teatree.core.overlay_loader import get_all_overlays

        try:
            incident_hooks = [overlay.incidents for overlay in get_all_overlays().values()]
        except ImproperlyConfigured:
            incident_hooks = []
        incidents = next((hook for hook in incident_hooks if hook is not None), None)
        if incidents is not None:
            incidents.scanner_faulted(label, exc, job.overlay)
        else:
            notify_scanner_error(label=label, exc=exc, overlay=job.overlay)
        partial = _tagged(list(exc.signals), job.overlay) if isinstance(exc, PartialScanError) else []
        return label, partial, f"ScannerError[{exc.error_class.value}]: {exc.detail or exc}"
    except Exception as exc:
        logger.exception("Scanner %s raised", label)
        _record_scanner_fault(label, type(exc).__name__, str(exc))
        return label, [], f"{type(exc).__name__}: {exc}"
    deadline = current_scan_deadline()
    if deadline is not None and time.monotonic() > deadline:
        from teatree.loop.phases.act import reconcile_scanned_prs

        # The tick rendered without these signals, so a late scan links its merge requests here or never.
        reconcile_scanned_prs(signals)
        return label, signals, ""
    try:
        ScannerFault.objects.heal(label)
    except Exception:
        logger.exception("Could not heal scanner fault for %s", label)
    return label, signals, ""


def _inbound_messaging_jobs(messaging: MessagingBackend, tag: str) -> list[_ScannerJob]:
    """The inbound-messaging scanner jobs (mentions / ask-reply / review-intent / red-card), sans nag."""
    return [
        _ScannerJob(scanner=SlackMentionsScanner(backend=messaging, overlay=tag), overlay=tag),
        # Applies each Slack reply to its live DeferredQuestion.
        _ScannerJob(scanner=AskUserQuestionReplyScanner(backend=messaging, overlay=tag), overlay=tag),
        # Owns the reactions-JSONL drain; the 👀-back self-ack rides inside it.
        _ScannerJob(scanner=SlackReviewIntentScanner(backend=messaging, overlay=tag), overlay=tag),
        # RED CARD detection — user's structural "fix it upstream"
        # signal. Runs alongside the review-intent scanner because both
        # drain reactions; this one only cares about ``:red_circle:`` /
        # ``:no_entry_sign:`` plus the literal phrase in DMs.
        _ScannerJob(scanner=RedCardScanner(backend=messaging, overlay=tag), overlay=tag),
        # Forge-approval poll for the merge-authorization waiting lane — drives REVIEW_REQUESTED PRs to APPROVED so the
        # waiting-digest DM + the (on-behalf-gated) approval reaction fire.
        # Resolves its own code host from the overlay; no messaging dependency.
        _ScannerJob(scanner=PrApprovalScanner(overlay=tag, recheck_checks=recheck_approval_checks), overlay=tag),
    ]


def single_overlay_messaging_jobs(messaging: MessagingBackend) -> list[_ScannerJob]:
    """Single-overlay (``overlay=""``) inbound-messaging scanner jobs — the SSOT."""
    return _inbound_messaging_jobs(messaging, "")


def owner_card_mirror_job() -> _ScannerJob:
    """The one job that gives a new owner card its Slack thread; the inbox loop's 60 s cadence runs it."""
    return _ScannerJob(
        scanner=DeferredQuestionPosterScanner(backend=messaging_from_overlay(), user_id=resolve_user_id()), overlay=""
    )
