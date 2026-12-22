"""Optional, default-OFF-gated single-scanner per-overlay job builders.

Each builder here shares one shape: call a ``_xxx_scanner_for(backend)``
factory, and return ``[]`` when it opts out (``None``) or a single
``_ScannerJob`` when it opts in. Split out of ``domain_jobs`` to stay under
the module-health LOC cap — this is a natural sub-concern of the
per-overlay domain builders registered in ``_PER_OVERLAY_DOMAIN_BUILDERS``.
"""

from functools import partial

from teatree.core.backend_factory import OverlayBackends
from teatree.core.intake.replay_projects import followed_gitlab_jobs, tracked_issue_projects, tracked_projects
from teatree.core.overlay_loader import get_all_overlays
from teatree.loop.job_identity import _ScannerJob
from teatree.loop.scanner_factories import (
    _architectural_review_scanner_for,
    _issue_disposition_scanner_for,
    _issue_intake_scanner_for,
    _pull_main_clone_scanner_for,
    _triage_assessor_scanner_for,
)
from teatree.loop.scanners import BoardReconcileScanner, Scanner
from teatree.loop.scanners.github_replay import GitHubIssueReplayScanner, GitHubReplayScanner, github_replay_reads
from teatree.loop.scanners.gitlab_replay import GitLabIssueReplayScanner, GitLabJobReplayScanner, GitLabReplayScanner


def _arch_review_jobs_for_overlay(backend: OverlayBackends) -> list[_ScannerJob]:
    """Periodic architectural-review scanner — core platform cadence, never opted out here."""
    return [_ScannerJob(scanner=_architectural_review_scanner_for(backend), overlay=backend.name)]


def _replay_scanners(backend: OverlayBackends) -> list[Scanner]:
    """Each forge's replay of the requests and issues *backend*'s overlay follows."""
    name, reads = backend.name, partial(github_replay_reads, overlay=backend.overlay)
    return [
        GitLabReplayScanner(projects=partial(tracked_projects, "gitlab", overlay=name)),
        GitLabIssueReplayScanner(projects=partial(tracked_issue_projects, "gitlab", overlay=name)),
        GitHubReplayScanner(projects=partial(tracked_projects, "github", overlay=name), reads=reads),
        GitHubIssueReplayScanner(projects=partial(tracked_issue_projects, "github", overlay=name), reads=reads),
    ]


def _housekeeping_jobs_for_overlay(backend: OverlayBackends, *, facts_only: bool = False) -> list[_ScannerJob]:
    """Per-overlay pull-main-clone scanner + the board reconcile.

    The board janitor is hosted here rather than on ``followup`` because
    ``followup`` is ``colleague_facing`` and is therefore skipped under an
    away-class mode — the very situation in which merged tickets pile up
    unreconciled. ``housekeeping`` is enabled, non-colleague-facing, and hourly.
    """
    jobs = [
        _ScannerJob(
            scanner=BoardReconcileScanner(overlay_name=backend.name, facts_only=facts_only), overlay=backend.name
        ),
    ]
    if facts_only:
        return jobs
    jobs.extend(_ScannerJob(scanner=scanner, overlay=backend.name) for scanner in _replay_scanners(backend))
    scanner = _pull_main_clone_scanner_for(backend)
    if scanner is not None:
        jobs.append(_ScannerJob(scanner=scanner, overlay=backend.name))
    return jobs


def _followed_job_replay_jobs_for_overlay(backend: OverlayBackends) -> list[_ScannerJob]:
    """The fast replay of the jobs an overlay reacts to; nothing for an overlay that declares none."""
    if not followed_gitlab_jobs(overlay=backend.name):
        return []
    scanner = GitLabJobReplayScanner(jobs=partial(followed_gitlab_jobs, overlay=backend.name))
    return [_ScannerJob(scanner=scanner, overlay=backend.name)]


def _issue_implementer_jobs_for_overlay(backend: OverlayBackends) -> list[_ScannerJob]:
    """Per-overlay issue-implementer scanner behind the default-OFF triple gate.

    Empty by default — :func:`_issue_intake_scanner_for` returns
    ``None`` unless the overlay opts in and has in-flight budget — so this
    domain slice contributes nothing to either fan-out path until an overlay
    enables the loop, keeping the registry/legacy parity green.
    """
    scanner = _issue_intake_scanner_for(backend)
    if scanner is None:
        return []

    named_overlay = get_all_overlays().get(backend.name)
    notice_scanners = named_overlay.intake_notice_scanners if named_overlay else None
    notices = notice_scanners(scanner) if notice_scanners is not None else []
    return [
        _ScannerJob(scanner=scanner, overlay=backend.name),
        *(_ScannerJob(scanner=notice, overlay=backend.name) for notice in notices),
    ]


def _issue_disposition_jobs_for_overlay(backend: OverlayBackends) -> list[_ScannerJob]:
    """Issue-disposition scanner scoped to the canonical core overlay.

    :func:`_issue_disposition_scanner_for` returns ``None`` unless the overlay is
    the canonical core one, keeping other people's backlogs outside this domain
    slice without a configurable admission gate.
    """
    scanner = _issue_disposition_scanner_for(backend)
    if scanner is None:
        return []
    return [_ScannerJob(scanner=scanner, overlay=backend.name)]


def _triage_assessor_jobs_for_overlay(backend: OverlayBackends) -> list[_ScannerJob]:
    """Per-overlay triage-assessor scanner, empty for an overlay with no code host."""
    scanner = _triage_assessor_scanner_for(backend)
    if scanner is None:
        return []
    return [_ScannerJob(scanner=scanner, overlay=backend.name)]
