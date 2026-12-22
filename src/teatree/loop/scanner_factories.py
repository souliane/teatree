"""Per-overlay scanner constructors + their config/identity helpers.

The ``_*_scanner_for`` builders and the host-fanout / identity / settings helpers
the per-overlay domain slices (``domain_jobs``) consume. Depends DOWN on
``job_identity``; reads effective settings + overlay discovery from
``teatree.config``. Carved out of the loop tick fan-out to stay under the module-health LOC cap.
"""

import logging
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, NamedTuple

from teatree import paths
from teatree.backends.slack.bot import SlackBotBackend
from teatree.config import UserSettings, clone_root, get_effective_settings
from teatree.config.repos_row import DeclaredReposError, RepoAction, allows
from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend, MessagingBackend
from teatree.core.intake.budget import read_intake_budget, release_deadlocked_holder
from teatree.core.intake.concurrency import resolve_intake_concurrency
from teatree.core.intake.github_intake_host import intake_github_host
from teatree.core.merge.substrate_standing import substrate_standing_authorization
from teatree.core.models import ImplementedIssueMarker
from teatree.core.overlay_repos import owned_repo_slugs
from teatree.core.overlays.repo_ownership import core_owner_overlay
from teatree.core.review.pr_inventory import mark_inventory_unknown, write_inventory
from teatree.core.review.review_route import ReviewedByFactory, review_route_for_slug
from teatree.core.worktree.clone_scan import find_clone_path
from teatree.deployment_mode import is_company
from teatree.loop.issue_intake_build import build_intake_scanner
from teatree.loop.job_identity import _TUPLE_PAIR
from teatree.loop.reconcile_lanes import reconcile_holder_pr_rows_best_effort, reconcile_settled_clears_best_effort
from teatree.loop.scanner_factory_broadcast_claims import (
    _own_author_identity,
    _review_taken_probe,
    _self_forge_identities,
)
from teatree.loop.scanner_factory_config import _user_identity_aliases_for_overlay
from teatree.loop.scanner_host_fanout import _competing_url_prefixes, _jobs_for_backend_hosts
from teatree.loop.scanners import (
    ArchitecturalReviewScanner,
    BackendChannelHistoryFetcher,
    CallCommandMergeKeystone,
    ClaudeSelfPrReviewScanner,
    ForgeMrStateClassifier,
    ForgePrApiClient,
    GlabPrApiClient,
    IssueDispositionScanner,
    IssueIntakeScanner,
    MrConflictJudge,
    MrTriageScanner,
    NullMergeNotifier,
    PrSweepScanner,
    PullMainCloneScanner,
    ReviewedPrHeadJudge,
    ReviewerPrsScanner,
    SlackBroadcastsScanner,
    SlackMergeNotifier,
    TaskSweepScanner,
    TriageAssessorScanner,
)
from teatree.loop.scanners.event_reactions.loops import BACKLOG_SWEEP_LOOP
from teatree.loop.scanners.head_lineage import ForgeLineageReader
from teatree.loop.scanners.my_prs import CiEnricher
from teatree.loop.scanners.phase_cadence import shared_row_gap_hours
from teatree.loop.scanners.pr_sweep_github import GitHubPrApiClient
from teatree.loop.scanners.review_channel_assignments import ReviewChannelAssignmentScanner
from teatree.loop.scanners.review_channel_fresh_posts import (
    FRESH_CURSOR_PREFIX,
    FreshPostsFetcher,
    FreshReviewPostsScanner,
)
from teatree.loop.scanners.review_nag import default_repo_owner
from teatree.loop.scanners.self_pr_gitlab import ForgeSelfPrApi
from teatree.loop.scanners.slack_broadcasts import ChannelHistoryFetcher
from teatree.loop.substrate_pinger import NotifyWithFallbackSubstratePinger
from teatree.loop.tick_resolvers import _allowed_url_prefixes_for_host
from teatree.skill_support.demands import ARCHITECTURAL_REVIEW_SKILL
from teatree.utils.git import remote_slug

if TYPE_CHECKING:
    from pathlib import Path

    from teatree.core.overlay import OverlayBase

logger = logging.getLogger(__name__)

ARCHITECTURAL_REVIEW_CADENCE_HOURS = 168
ARCHITECTURAL_REVIEW_AFTER_MERGE_COUNT = 25
PULL_MAIN_CLONE_CADENCE_HOURS = 1

# Re-exported for ``tick`` / ``domain_jobs`` / the builder tests, which import the
# host fan-out from this module; its body lives in ``scanner_host_fanout``.
__all__ = ["_competing_url_prefixes", "_jobs_for_backend_hosts"]


def _resolve_broadcast_channels(config: object) -> list[tuple[str, str]]:
    """Read the overlay's broadcast channels."""
    multi_getter = getattr(config, "get_review_broadcast_channels", None)
    if callable(multi_getter):
        try:
            raw = multi_getter()
        except TypeError:
            raw = None
        if isinstance(raw, list):
            return [pair for pair in raw if isinstance(pair, tuple) and len(pair) == _TUPLE_PAIR]
    return []


def _broadcast_channel_ids(config: object) -> tuple[str, ...]:
    return tuple(cid for _name, cid in _resolve_broadcast_channels(config) if cid)


def _channel_reader(config: object) -> Callable[[], tuple[str, ...]] | None:
    """The overlay's review channels, read when its scanner runs; ``None`` when it names none.

    A list that cannot be read now still gets its scanner, which reports the failed read when it runs, so the read
    fails that one job and never the loop that builds its jobs.
    """
    read = partial(_broadcast_channel_ids, config)
    try:
        return read if read() else None
    except DeclaredReposError:
        logger.warning("the review channels could not be read; their scanners report it when they run", exc_info=True)
        return read


def _review_channel_assignments_scanner_for(backend: OverlayBackends) -> ReviewChannelAssignmentScanner | None:
    """A personal instance's bot sits in no review channel, so the hand-overs there are read as its person."""
    messaging = backend.messaging
    if is_company() or backend.overlay is None or not isinstance(messaging, SlackBotBackend):
        return None
    link_of = backend.overlay.review_handover_link
    if link_of is None or not messaging.user_token or (channels := _channel_reader(backend.overlay.config)) is None:
        return None
    return ReviewChannelAssignmentScanner(messaging, channels, link_of, overlay=backend.name)


class _BroadcastSource(NamedTuple):
    overlay: "OverlayBase"
    messaging: MessagingBackend
    channels: Callable[[], tuple[str, ...]]


def _broadcast_source(backend: OverlayBackends) -> _BroadcastSource | None:
    """The overlay's review channels and the backend that reads them; ``None`` when either is missing."""
    overlay = backend.overlay
    if overlay is None or backend.messaging is None or (channels := _channel_reader(overlay.config)) is None:
        return None
    return _BroadcastSource(overlay, backend.messaging, channels)


def _slack_broadcasts_scanner_for(backend: OverlayBackends) -> SlackBroadcastsScanner | None:
    """Build a per-overlay broadcast scanner from the overlay's review channel.

    The scanner polls the overlay's configured review channel for
    MR-link broadcasts so a reviewer-role tag in a review channel
    triggers the same downstream dispatch as a direct ``:eyes:``
    reaction. Returns ``None`` when the overlay has no Python class
    (TOML-only), no messaging backend resolved, or no review channel
    configured — those three combinations make the scanner a no-op.
    """
    source = _broadcast_source(backend)
    if source is None:
        return None
    return _broadcasts_scanner(backend, source, BackendChannelHistoryFetcher(backend=source.messaging))


def _fresh_review_posts_scanner_for(backend: OverlayBackends) -> FreshReviewPostsScanner | None:
    """The review channels' new posts each minute, handled by a broadcast scanner built only when one came."""
    source = _broadcast_source(backend)
    if source is None:
        return None
    build = partial(_broadcasts_scanner, backend, source, cursor_prefix=FRESH_CURSOR_PREFIX)
    return FreshReviewPostsScanner(source.channels, FreshPostsFetcher(backend=source.messaging), build)


def _broadcasts_scanner(
    backend: OverlayBackends, source: _BroadcastSource, fetch: ChannelHistoryFetcher, cursor_prefix: str = ""
) -> SlackBroadcastsScanner:
    return SlackBroadcastsScanner(
        backend=source.messaging,
        channels=source.channels,
        fetch_channel_history=fetch,
        classify_mrs=ForgeMrStateClassifier(),
        overlay=backend.name,
        current_gitlab_username=_own_author_identity(backend),
        owner_identities=_user_identity_aliases_for_overlay(backend.name),
        review_taken=_review_taken_probe(source.overlay, _self_forge_identities(backend)),
        cursor_prefix=cursor_prefix,
    )


def _pr_sweep_scanner_for(backend: OverlayBackends, *, slack_user_id: str) -> PrSweepScanner | None:
    """Build a per-overlay PR-sweep scanner from the overlay's followup repos.

    Repo list comes from ``overlay.get_followup_repos()``. Returns
    ``None`` when the overlay has no Python class or no repos configured.
    ``solo_repos`` opts each factory-reviewed repository into the single-author bypass
    — a direct merge that skips the per-diff CLEAR — repository by repository,
    so a colleague-reviewed repository keeps the CLEAR path for itself only.
    """
    overlay = backend.overlay
    if overlay is None:
        return None
    repos = tuple(overlay.get_followup_repos())
    if not repos:
        return None
    gitlab_token = overlay.config.get_gitlab_token()
    notifier: SlackMergeNotifier | NullMergeNotifier
    if backend.messaging is not None and slack_user_id:
        notifier = SlackMergeNotifier(backend=backend.messaging, user_id=slack_user_id)
    else:
        notifier = NullMergeNotifier()
    solo_repos = frozenset(
        repo.casefold()
        for repo in repos
        if review_route_for_slug(repo, overlay_name=backend.name) is ReviewedByFactory.THE_FACTORY
    )
    # Spend the authorisations whose PR already settled before the sweep reads
    # the backlog, so the operator alarm converges to zero instead of standing forever.
    reconcile_settled_clears_best_effort()
    return PrSweepScanner(
        repos=repos,
        inventory_writer=write_inventory,
        inventory_invalidator=mark_inventory_unknown,
        # A bare slug carries no host, so the per-slug forge guard is what stops a repo on
        # another forge being read as "no open MRs".
        api=ForgePrApiClient(gitlab=GlabPrApiClient(token=gitlab_token), github=GitHubPrApiClient(backend.name)),
        keystone=CallCommandMergeKeystone(),
        notifier=notifier,
        overlay=backend.name,
        solo_repos=solo_repos,
        # Scope the review-arm to the operator's own PRs — a colleague's
        # open PR in a watched repo must never be auto-scheduled for review.
        self_identities=backend.identities,
        # Ping-and-hold: a held SUBSTRATE merge DMs the owner once (deduped per
        # diff via the BotPing ledger) so substrate is never auto-merged silently.
        substrate_pinger=NotifyWithFallbackSubstratePinger(),
        # The owner's standing substrate order is a recorded grant. With none the substrate
        # stays held-for-owner; with one the sweep auto-merges a substrate PR that passes
        # EVERY gate and DMs the owner "informed, not asked".
        substrate_standing_authorizer=substrate_standing_authorization(overlay_name=backend.name).delegated_by,
        # A clearance follows a merge of main to the new head when the PR's patch is unchanged.
        head_lineage=ForgeLineageReader(),
    )


def _pull_main_clone_scanner_for(backend: OverlayBackends) -> PullMainCloneScanner | None:
    """Build a per-overlay pull-main-clone scanner from the overlay's workspace repos.

    Repo list comes from ``overlay.get_workspace_repos()``; each name is
    resolved to its on-disk main clone under the CLONE root
    (``config.clone_root()``, ``~/workspace``) via
    :func:`teatree.core.worktree.clone_scan.find_clone_path` (the same namespace-
    aware resolver provisioning/cleanup use). A repo with no clone on disk
    is dropped — there is nothing to pull. The marker/signal label is
    namespaced ``"<overlay>:<repo>"`` so two overlays that share a repo
    basename keep independent cadence ledgers.

    Returns ``None`` when the overlay has no Python class or no workspace
    repo resolves to a clone.
    """
    overlay = backend.overlay
    if overlay is None:
        return None
    workspace = clone_root()
    repos: list[tuple[str, Path]] = []
    for repo_name in overlay.get_workspace_repos():
        clone = find_clone_path(workspace, repo_name)
        if clone is None:
            continue
        repos.append((f"{backend.name}:{repo_name}", clone))
    if not repos:
        return None
    return PullMainCloneScanner(
        repos=tuple(repos),
        cadence_hours=PULL_MAIN_CLONE_CADENCE_HOURS,
    )


def _self_pr_review_scanner_for(backend: OverlayBackends) -> ClaudeSelfPrReviewScanner | None:
    """Build the per-overlay SELF-authored-PR review scanner.

    Self-authored open PRs are ALWAYS admitted to the review board: this sweeps
    the owner's own open PRs and enqueues one review task per un-reviewed head SHA
    (per-SHA dedup = "since last review"). It is the SAME quality gate colleague
    PRs get — the review execution is blind to author.

    The scanner routes to ``reviewing`` → ``t3:reviewer``. Repo list comes from
    ``overlay.get_followup_repos()`` (same source as
    :class:`PrSweepScanner`). Returns ``None`` when the overlay has no Python class
    or no followup repos.
    """
    overlay = backend.overlay
    if overlay is None:
        return None
    # Review exemption stops asking colleagues, never the owner's own self-review.
    repos = tuple(overlay.get_followup_repos())
    if not repos:
        return None
    api = ForgeSelfPrApi.for_overlay(overlay.config)
    return ClaudeSelfPrReviewScanner(repos=repos, api=api, overlay=backend.name)


def _task_sweep_scanner_for(backend: OverlayBackends, *, recheck_interval_hours: int) -> TaskSweepScanner | None:
    """Build a per-overlay task-sweep scanner.

    Verifies open teatree Task rows against their artifact's terminal state via
    the overlay's ``is_issue_done`` hook. Returns ``None`` when the overlay has
    no Python class (the scanner needs the overlay object as its terminal-state
    oracle). The
    per-task recheck/idempotency window comes from
    ``TASK_SWEEP_RECHECK_INTERVAL_HOURS``.
    """
    overlay = backend.overlay
    if overlay is None:
        return None
    return TaskSweepScanner(
        overlay=overlay,
        overlay_name=backend.name,
        recheck_interval_hours=recheck_interval_hours,
    )


def _architectural_review_scanner_for(backend: OverlayBackends) -> ArchitecturalReviewScanner:
    """Build a per-overlay architectural-review scanner from teatree-core config.

    Re-architecture: the architectural-review cadence is a
    teatree-core platform behaviour that applies uniformly to every
    overlay's worktrees, NOT a per-overlay opt-in. The settings live on
    :class:`teatree.config.UserSettings` (DB-home in the ``ConfigSetting``
    store, with optional per-overlay overrides via the
    standard ``[overlays.<name>]`` shape — see
    ``OVERLAY_OVERRIDABLE_SETTINGS``). The scanner is instantiated once
    per registered overlay so each overlay's task queue gets its own
    cadence. Turning the review off is the ``arch_review`` Loop row (or a preset
    masking it), never a per-scanner flag.

    This does not skip overlays without a Python class — the scanner only needs
    ``backend.name`` to operate.
    """
    return ArchitecturalReviewScanner(
        overlay_name=backend.name,
        skill=ARCHITECTURAL_REVIEW_SKILL,
        cadence_hours=ARCHITECTURAL_REVIEW_CADENCE_HOURS,
        after_merge_count=ARCHITECTURAL_REVIEW_AFTER_MERGE_COUNT,
    )


def _issue_intake_scanner_for(backend: OverlayBackends) -> IssueIntakeScanner | None:
    """Build the per-overlay unified intake scanner behind the triple gate.

    Returns a scanner ONLY when the intake loop is opted in for this overlay AND
    the in-flight budget has room. Two of the triple gate's three checks live
    here; the third — per-issue claim idempotency — lives in the scanner
    (:meth:`ImplementedIssueMarker.claim` returns ``None`` for an already-claimed
    issue).

    The scanner is emitted at a FULL budget too, with ``can_claim=False``: it claims
    nothing, but it still runs the per-tick heartbeat sweep (an in-flight claim would
    otherwise expire and be stolen mid-dispatch) and still records the queue it cannot
    act on. Returning ``None`` here is what made starvation invisible — the forge was
    never asked, so an issue that never got a slot was never even seen.

    The in-flight limit is the recorded measured admission count.
    """
    from teatree.core.admission_governor import MERGE_STUCK_AFTER_TICKS, read_merge_signal

    if (code_host := backend.host or intake_github_host(backend.overlay)) is None:
        return None
    reconcile_holder_pr_rows_best_effort(backend.name)
    # Self-heal the in-flight budget BEFORE reading it. A marker orphaned
    # while the pipeline was down never leaves ``dispatched``/``ticket_created``,
    # so it strands its slot and the budget gate reads false forever.
    ImplementedIssueMarker.objects.reconcile_stale(backend.name)
    limit = resolve_intake_concurrency()
    budget = read_intake_budget(backend.name, limit)
    # Waiting out a budget held entirely by claims going nowhere would admit no issue meanwhile.
    released = release_deadlocked_holder(budget)
    if released is not None:
        logger.warning("issue intake broke a deadlocked budget by releasing its longest-held slot: %s", released)
        budget = read_intake_budget(backend.name, limit)
    can_claim = not budget.at_budget
    if not can_claim:
        # Without this the tick returns None, does nothing and reports success —
        # enabled loop, advancing last-run stamp, no error, and no surface anywhere
        # saying intake is at budget and claiming nothing.
        logger.warning("%s", budget.report())
    if can_claim:
        # Do not deepen a pile that cannot land. When every open PR is one the
        # merge sweep keeps refusing, the constraint is downstream and another claimed
        # issue cannot help — it only adds inventory. Claiming stops; the heartbeat
        # sweep below still runs so no in-flight claim expires, and the ship and review
        # lanes are untouched, so the work that CLEARS the pile keeps going. The brake
        # releases itself as soon as one PR starts moving again.
        merge = read_merge_signal(overlay=backend.name)
        if merge.stalled:
            can_claim = False
            logger.warning(
                "issue intake is claiming nothing new: %d of %d open PR(s) refused by the merge sweep "
                "%d+ consecutive times — clear the pipeline before adding to it",
                merge.stuck_prs,
                merge.open_prs,
                MERGE_STUCK_AFTER_TICKS,
            )
    return build_intake_scanner(backend, code_host, can_claim=can_claim, max_concurrent=limit)


def _core_checkout_slug() -> str:
    """The ``owner/repo`` slug of the checkout that holds core, ``""`` when it has no remote."""
    return remote_slug(repo=str(paths.teatree_source_root())) or ""


def _issue_disposition_scanner_for(backend: OverlayBackends) -> IssueDispositionScanner | None:
    """Build the issue-disposition scanner for the overlay that owns core's own repos.

    Returns a scanner ONLY for the core-owner overlay (``t3-teatree`` while registered, else the overlay
    owning teatree's checkout), and none when a retired core has no owner. Closing an issue is a judgement
    about someone's backlog, and this loop may make it only about repos teatree itself
    owns, and that rule is
    POSTURE-INDEPENDENT: it holds in ``present`` exactly as it holds under an egress
    forbid, which is why it is a condition here rather than an egress opinion. The
    constraint is stated in the loop's shipped description too, so the loop file, the
    dash and the doctor all show it.

    Scoped at BOTH boundaries: only the canonical backend gets a scanner, and its
    assignee search carries only the slug of the checkout that holds core to the forge:
    with one overlay left it owns every product repo too, and this loop may not close an
    issue there. A checkout with no remote slug gets no scanner rather than the overlay's
    whole list or the host's account-wide assigned-issue listing.

    This loop is also mechanical, so the owner's usual home for such a constraint — the
    loop's PROMPT — does not exist: its signals route to ``close_dead_issue``, which is
    physically unable to enqueue work. No agent, no prompt.

    Neither evidence bucket takes a repo from here: the listing spans every owned repo,
    so the duplicate search and the obsolescence oracle both follow each candidate to its
    own repo, and a repo with no local clone is unjudgeable and keeps its issue open.
    """
    if backend.name != core_owner_overlay():
        return None
    code_host = backend.host
    core_slug = _core_checkout_slug()
    if code_host is None or not core_slug:
        logger.info("issue-disposition scanner omitted: no code host or no remote slug for the core checkout")
        return None
    return IssueDispositionScanner(
        host=code_host,
        repo_slugs=(core_slug,),
        overlay_name=backend.name,
        identities=backend.identities,
        path_exists=_path_exists_in_own_clone,
    )


def _triage_assessor_scanner_for(backend: OverlayBackends) -> TriageAssessorScanner | None:
    """Build a per-overlay triage-assessor scanner behind its master gate.

    ``None`` when the overlay has no code host (nothing to list issues on) — whether the
    loop runs at all is the active preset's opinion. The scanner never writes to the
    host — it only queues an assessment task behind the ask-gate. It reads only the
    overlay's repositories the ticket sweep covers, never a product repository.
    """
    code_host = backend.host
    if code_host is None:
        return None
    return TriageAssessorScanner(
        host=code_host,
        overlay_name=backend.name,
        identities=backend.identities,
        repo_slugs=tuple(
            slug
            for slug in owned_repo_slugs(backend.overlay)
            if allows(slug, RepoAction.SWEEP_ISSUES, forge=code_host.forge)
        ),
        cadence_hours=shared_row_gap_hours(BACKLOG_SWEEP_LOOP),
    )


def _mr_triage_scanner_for(
    backend: OverlayBackends,
    *,
    ci_enricher: CiEnricher,
    ask_owner_on_missing_review: bool = True,
) -> MrTriageScanner | None:
    """Build the MR-triage surveyor for an overlay with a code host.

    ``None`` when the overlay has no code host (no MRs to read). The nag-patience
    inputs are resolved from the same overlay hook the review nag uses, so the two can
    never disagree about how long a repo waits.

    *ci_enricher* is required, not optional: GitLab's MR list payload carries no
    pipeline, so a surveyor without one reads UNKNOWN for every merge request on that
    forge. The caller passes the enricher it already holds so the per-tick read budget
    stays one shared bound rather than one per scanner.
    """
    code_host = backend.host
    if code_host is None:
        return None
    overlay = backend.overlay
    return MrTriageScanner(
        host=code_host,
        overlay_name=backend.name,
        identities=backend.identities,
        allowed_url_prefixes=_allowed_url_prefixes_for_host(backend, code_host),
        ci_enricher=ci_enricher,
        repo_owner=overlay.repo_owner_for_slug if overlay is not None else default_repo_owner,
        ask_owner_on_missing_review=ask_owner_on_missing_review,
    )


def _reviewed_pr_head_judge_for(
    backend: OverlayBackends, code_host: CodeHostBackend, all_backends: tuple[OverlayBackends, ...]
) -> ReviewedPrHeadJudge:
    """Build the per-host reviewed-head watch, claimed to its overlay's repositories like its sibling scanners."""
    return ReviewedPrHeadJudge(
        host=code_host,
        overlay_name=backend.name,
        allowed_url_prefixes=_allowed_url_prefixes_for_host(backend, code_host),
        competing_url_prefixes=_competing_url_prefixes(
            this_backend=backend, code_host=code_host, all_backends=all_backends
        ),
    )


def _reviewer_prs_scanner_for(
    backend: OverlayBackends, code_host: CodeHostBackend, all_backends: tuple[OverlayBackends, ...]
) -> ReviewerPrsScanner:
    """Build the per-host review intake of colleague merge requests, claimed to its overlay's repositories."""
    return ReviewerPrsScanner(
        host=code_host,
        identities=backend.identities,
        overlay_name=backend.name,
        allowed_url_prefixes=_allowed_url_prefixes_for_host(backend, code_host),
        competing_url_prefixes=_competing_url_prefixes(
            this_backend=backend, code_host=code_host, all_backends=all_backends
        ),
    )


def _mr_conflict_judge_for(backend: OverlayBackends, code_host: CodeHostBackend) -> MrConflictJudge:
    """Build the per-host merge-conflict judge.

    Per HOST rather than per overlay because the conflict probe is a forge call:
    it must go to the host the merge request lives on, and an overlay can reach
    more than one GitLab host.
    """
    return MrConflictJudge(
        host=code_host,
        allowed_url_prefixes=_allowed_url_prefixes_for_host(backend, code_host),
        overlay_name=backend.name,
    )


def _path_exists_in_own_clone(repo: str, path: str) -> bool | None:
    """Whether *path* exists in *repo*'s own clone; ``None`` when no clone of *repo* resolves.

    Another repo's clone says nothing about this one, and an absent clone cannot prove a
    path gone, so neither may count as evidence for closing an issue.
    """
    clone = find_clone_path(clone_root(), repo)
    return None if clone is None else (clone / path).exists()


def _effective_settings_for_overlay(overlay_name: str) -> "UserSettings":
    """Resolve :class:`UserSettings` for *overlay_name*.

    The scanner-builders fan out over every registered overlay, so they resolve by name rather than via
    ``T3_OVERLAY_NAME``. Kept as a module-local indirection so the call sites and the builder tests that patch this
    name stay unchanged.
    """
    return get_effective_settings(overlay_name)
