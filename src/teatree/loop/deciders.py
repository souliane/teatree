"""The decision objects the event reactions call, one builder per kind, wired as the scanner loops wire theirs."""

from teatree.core.backend_factory import iter_overlay_backends
from teatree.loop.scanner_factories import (
    _mr_conflict_judge_for,
    _reviewed_pr_head_judge_for,
    _reviewer_prs_scanner_for,
)
from teatree.loop.scanners import MrConflictJudge, ReviewedPrHeadJudge, ReviewerPrsScanner


def reviewed_head_judges() -> list[ReviewedPrHeadJudge]:
    backends = tuple(iter_overlay_backends())
    return [_reviewed_pr_head_judge_for(backend, host, backends) for backend in backends for host in backend.hosts]


def conflict_judges() -> list[MrConflictJudge]:
    return [_mr_conflict_judge_for(backend, host) for backend in iter_overlay_backends() for host in backend.hosts]


def review_intake_scanners() -> list[ReviewerPrsScanner]:
    backends = tuple(iter_overlay_backends())
    return [_reviewer_prs_scanner_for(backend, host, backends) for backend in backends for host in backend.hosts]
