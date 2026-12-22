"""Global (non-overlay) cadence-scanner builders + the default-jobs assembler.

The teatree-CORE global scanners (news / provision-smoke / eval /
resource-pressure) plus ``build_default_jobs`` / ``build_default_scanners`` that
fan the global dispatch set + per-overlay slices into the tick. Depends DOWN on
``domain_jobs`` (``jobs_for_domain`` / ``_jobs_for_overlay_backend``). Carved out
of the loop tick fan-out to stay under the module-health LOC cap.
"""

import logging
from pathlib import Path

from teatree.config import discover_active_overlay, get_effective_settings
from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend, MessagingBackend
from teatree.core.models.dream_gap_ledger import dream_umbrella_url
from teatree.core.overlay_loader import get_overlay
from teatree.core.overlays.repo_ownership import core_owner_overlay, running_overlay_name
from teatree.core.review.pr_inventory import mark_inventory_unknown, write_inventory
from teatree.loop.domain_jobs import _jobs_for_overlay_backend, jobs_for_domain, single_overlay_messaging_jobs
from teatree.loop.job_identity import Domain, _ScannerJob
from teatree.loop.scanners import (
    ArtifactEvictionScanner,
    BacklogSweepScanner,
    DbBackupScanner,
    GitLabEventsScanner,
    MyPrsScanner,
    NotionViewScanner,
    RatchetStalenessScanner,
    ResourcePressureScanner,
    ReviewerPrsScanner,
    Scanner,
    ScanningNewsScanner,
    SnapshotWarmerScanner,
)
from teatree.loop.scanners.event_reactions.loops import BACKLOG_SWEEP_LOOP, NEWS_LOOP
from teatree.loop.scanners.notion_view import NotionLike
from teatree.loop.scanners.phase_cadence import shared_row_gap_hours
from teatree.loop.scanners.pr_findings import RecordedVerdictReader
from teatree.loop.tick_resolvers import _web_origin_for_host
from teatree.paths import SourceTree
from teatree.skill_support.demands import BACKLOG_SWEEP_SKILL, SCANNING_NEWS_SKILL

logger = logging.getLogger(__name__)

SNAPSHOT_WARMER_MAX_AGE_DAYS = 1


def _active_overlay_anchor() -> str | None:
    """The registered overlay the global per-overlay scanners anchor their tasks on, or ``None``.

    The active overlay when it is registered, else the core-owner overlay, else the running
    one. A clone- or deploy-directory basename no registered overlay can dispatch (the
    ``teatree-deploy`` deploy-dirname leak) and a core that is not installed are never stamped onto a
    scanner ticket; with nothing registered to anchor on the scanner is not built.
    """
    from teatree.core.overlay_loader import resolve_overlay_name

    active = discover_active_overlay()
    registered = resolve_overlay_name(active.name) if active is not None else None
    return registered or core_owner_overlay() or running_overlay_name() or None


def _dogfood_smoke_scanner() -> Scanner | None:
    """Wire the global provision-smoke scanner."""
    from teatree.loop.scanners.provision_smoke import build_provision_smoke_scanner

    return build_provision_smoke_scanner(
        resolve_target=lambda: get_overlay().config.dogfood_smoke_target, resolve_core_owner=core_owner_overlay
    )


def _resolve_t3_repo() -> Path | None:
    """Resolve the editable teatree clone path from the ``FACTORY_SRC_DIR`` env var.

    Returns ``None`` when the env var is unset, points at a missing
    directory, or points at a directory that does not look like a
    teatree clone (no ``pyproject.toml`` + ``.git``). Worktrees still
    qualify — ``.git`` may be a file pointing at the main clone's
    object store.
    """
    candidate = SourceTree.configured()
    if candidate is None or not (candidate / "pyproject.toml").is_file():
        return None
    git_entry = candidate / ".git"
    if not (git_entry.is_dir() or git_entry.is_file()):
        return None
    return candidate.resolve()


def _resource_pressure_scanner() -> ResourcePressureScanner:
    """Build the global resource-pressure scanner.

    A single global :class:`ResourcePressureScanner` (``overlay=""``) — disk/RAM
    pressure is a host-level concern, not any one overlay's tracked work. Whether the loop
    runs at all is the ``resource_pressure`` ``Loop`` row's preset opinion.

    The scanner exposes only safe reclamation steps; legacy destructive flags and
    heuristic worktree/process actions have been removed.
    """
    return ResourcePressureScanner()


def _artifact_eviction_scanner() -> ArtifactEvictionScanner:
    """Wire the global dormant-artifact sweep.

    Unconditional, and that is the design rather than an omission: a candidate is deleted
    only once it is PROVED reconstructible — rebuild inputs present, no live process in
    the checkout, no symlink resolving at it, and the population complete enough to say so
    — and anything unprovable is kept silently. A switch in front of that adds no safety a
    proof does not already give, and an off-by-default one only guarantees the reclaim
    never happens.
    """
    return ArtifactEvictionScanner()


def _snapshot_warmer_scanner() -> SnapshotWarmerScanner | None:
    """Build the global snapshot-warmer scanner from teatree-core config.

    Returns ``None`` when the active overlay declares no DSLR-backed configs
    (:meth:`ProvisioningHooks.snapshot_warmer_configs` default empty — nothing
    to warm). Per-overlay scoped like the reaper.
    """
    from teatree.core.overlay_loader import get_overlay

    overlay_name = _active_overlay_anchor()
    if overlay_name is None:
        return None
    try:
        overlay = get_overlay(overlay_name)
    except Exception:  # noqa: BLE001 — an unresolvable overlay means nothing to warm, not a tick crash
        return None
    configs = overlay.snapshot_warmer_configs()
    if not configs:
        return None
    return SnapshotWarmerScanner(configs=configs, max_age_days=SNAPSHOT_WARMER_MAX_AGE_DAYS)


def _gitlab_events_scanner() -> GitLabEventsScanner | None:
    """Build the GitLab group-webhook pull job; an empty ``gitlab_events_subscription`` is OFF."""
    from teatree.core.overlay_loader import get_overlay

    if not (subscription := get_effective_settings().gitlab_events_subscription):
        return None
    return GitLabEventsScanner(subscription=subscription, token_source=get_overlay().config.get_pubsub_token_source())


def _db_backup_scanner() -> DbBackupScanner:
    """Build the global control-DB backup scanner.

    The backup targets teatree's OWN control DB (resolved from the live Django connection),
    so — unlike the snapshot warmer — it carries no overlay anchor.
    """
    return DbBackupScanner()


def _ratchet_staleness_scanner() -> RatchetStalenessScanner | None:
    """Build the reference-ratchet staleness scanner — the core clone gates it.

    Returns ``None`` when no editable teatree clone resolves (a non-editable install
    has no core tree to read), so the loop is silent rather than guessing at a path.
    It carries no switch of its own: it is a duty of the ``housekeeping`` loop, whose row and
    preset decide whether it runs. Read-only and overlay-agnostic —
    the ratchet is teatree's own tree, not an overlay's.
    """
    repo = _resolve_t3_repo()
    if repo is None:
        return None
    return RatchetStalenessScanner(repo=repo)


def _scanning_news_scanner() -> ScanningNewsScanner | None:
    """Build a global scanning-news scanner from teatree-core config.

    The news-scan cadence is a teatree-core platform behaviour
    that runs once per day regardless of which overlays are registered.
    The settings live on :class:`teatree.config.UserSettings` (DB-home in
    the ``ConfigSetting`` store, with optional per-overlay
    overrides).

    The overlay-anchor identity is resolved via :func:`_active_overlay_anchor`
    rather than baked into the scanner module; with no registered overlay to anchor on
    the scanner is not built.
    """
    overlay_name = _active_overlay_anchor()
    if overlay_name is None:
        return None
    return ScanningNewsScanner(
        overlay_name=overlay_name,
        skill=SCANNING_NEWS_SKILL,
        cadence_hours=shared_row_gap_hours(NEWS_LOOP),
    )


def _backlog_sweep_scanner() -> BacklogSweepScanner | None:
    """Build a global backlog-sweep scanner from teatree-core config.

    The ``backlog_sweep`` ``Loop`` row and the active preset are the single switch.

    The overlay-anchor identity is resolved via :func:`_active_overlay_anchor`, and the
    scanner is not built without one — mirroring :func:`_scanning_news_scanner`.
    """
    overlay_name = _active_overlay_anchor()
    if overlay_name is None:
        return None
    return BacklogSweepScanner(
        overlay_name=overlay_name,
        skill=BACKLOG_SWEEP_SKILL,
        dream_umbrella_url=dream_umbrella_url(),
        cadence_hours=shared_row_gap_hours(BACKLOG_SWEEP_LOOP),
    )


def build_default_jobs(
    *,
    backends: list[OverlayBackends] | None = None,
    host: CodeHostBackend | None = None,
    messaging: MessagingBackend | None = None,
    notion_client: NotionLike | None = None,
) -> list[_ScannerJob]:
    """Build the default scanner jobs from one or more overlays.

    Pass *backends* to scan multiple overlays in one tick (each gets its
    own host/messaging credentials). The *host*/*messaging* shape
    is preserved for callers that resolve a single overlay themselves.
    """
    jobs: list[_ScannerJob] = jobs_for_domain(Domain.DISPATCH)
    # Periodic scanning-news scanner — teatree-CORE global (not
    # per-overlay). Daily cadence is teatree-platform config; the queued
    # task is anchored on the `teatree` overlay placeholder ticket so
    # the dispatcher routes through the standard pending-task pipeline.
    # Global teatree-CORE scanners (news + provision smoke).
    # Backlog-sweep is a global teatree-CORE scanner too, but ships
    # DEFAULT-OFF (its kill switch defaults ON): the builder returns None
    # until the user opts in, so the ``if s`` filter naturally excludes it.
    jobs.extend(
        _ScannerJob(scanner=s, overlay="")
        for s in (
            _scanning_news_scanner(),
            _dogfood_smoke_scanner(),
            _backlog_sweep_scanner(),
            # Resource-pressure — global host-level disk/RAM auto-free.
            _resource_pressure_scanner(),
            #  snapshot warmer — keeps every overlay-
            # declared reference DB's DSLR snapshot current out-of-band.
            _snapshot_warmer_scanner(),
            # Daily control-DB backup — cadence-gated snapshot + keep-last-N-days
            # retention of teatree's OWN control DB.
            _db_backup_scanner(),
        )
        if s
    )

    if backends:
        all_backends = tuple(backends)
        for backend in backends:
            jobs.extend(_jobs_for_overlay_backend(backend, all_backends=all_backends))
    else:
        if host is not None:
            jobs.extend(
                [
                    _ScannerJob(
                        scanner=MyPrsScanner(
                            host=host,
                            overlay_name="",
                            host_origin=_web_origin_for_host(host),
                            inventory_writer=write_inventory,
                            inventory_invalidator=mark_inventory_unknown,
                            verdict_reader=RecordedVerdictReader(),
                        ),
                        overlay="",
                    ),
                    _ScannerJob(scanner=ReviewerPrsScanner(host=host), overlay=""),
                ],
            )
        if messaging is not None:
            # Single-overlay inbound messaging goes through the ONE shared
            # SSOT builder (mentions / DM / ask-reply / review-intent / red-card),
            # so this path can never re-drop AskUserQuestionReplyScanner.
            jobs.extend(single_overlay_messaging_jobs(messaging))

    if notion_client is not None:
        jobs.append(_ScannerJob(scanner=NotionViewScanner(client=notion_client), overlay=""))
    return jobs


def build_default_scanners(
    *,
    host: CodeHostBackend | None,
    messaging: MessagingBackend | None,
    notion_client: NotionLike | None = None,
) -> list[Scanner]:
    """Single-overlay scanner builder kept for tests and ad-hoc CLI use."""
    return [
        job.scanner
        for job in build_default_jobs(
            host=host,
            messaging=messaging,
            notion_client=notion_client,
        )
    ]
