import dataclasses
import logging
from unittest.mock import MagicMock, patch

import pytest

from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.review.pr_inventory import mark_inventory_unknown, write_inventory
from teatree.loop.domain_ship_jobs import _ship_jobs_for_overlay
from teatree.loop.job_identity import _ScannerJob
from teatree.loop.scanners import MyPrsScanner
from teatree.loop.scanners.unaudited_merge import UnauditedMergeScanner


def _backend(*, host_count: int) -> OverlayBackends:
    overlay = MagicMock()
    overlay.config.get_review_broadcast_channels.return_value = []
    overlay.get_followup_repos.return_value = []
    overlay.get_workspace_repos.return_value = []
    return OverlayBackends(
        name="example",
        hosts=tuple(MagicMock(spec=CodeHostBackend) for _ in range(host_count)),
        messaging=None,
        ready_labels=(),
        overlay=overlay,
    )


def _ship_jobs(backend: OverlayBackends) -> list[_ScannerJob]:
    with (
        patch("teatree.loop.domain_ship_jobs.owned_repo_slugs", return_value=("acme/widget",)),
        patch("teatree.loop.domain_ship_jobs._user_identity_aliases_for_overlay", return_value=("owner",)),
    ):
        return _ship_jobs_for_overlay(backend, all_backends=(backend,))


def _detectors(backend: OverlayBackends) -> list[UnauditedMergeScanner]:
    return [job.scanner for job in _ship_jobs(backend) if isinstance(job.scanner, UnauditedMergeScanner)]


def test_own_pr_scanner_writes_and_invalidates_the_inventory_the_board_reads() -> None:
    """Mutant: drop either port and the tick stops feeding (or retracting) the directory the dash reads."""
    scanners = [job.scanner for job in _ship_jobs(_backend(host_count=1)) if isinstance(job.scanner, MyPrsScanner)]
    assert [(s.overlay_name, s.inventory_writer, s.inventory_invalidator) for s in scanners] == [
        ("example", write_inventory, mark_inventory_unknown)
    ]


def test_ship_jobs_watch_each_owned_repo_knowing_the_owners_logins() -> None:
    detectors = _detectors(_backend(host_count=1))
    assert [(d.repos, d.overlay, d.owner_logins) for d in detectors] == [(("acme/widget",), "example", ("owner",))]


@pytest.mark.parametrize(
    ("serves", "forges", "watched_on"),
    [
        ("github", ("gitlab", "github"), ["github"]),
        ("gitlab", ("gitlab", "github"), ["gitlab"]),
        ("github", ("gitlab",), []),
    ],
)
def test_the_merges_of_a_repo_are_watched_on_the_forge_that_serves_it(
    serves: str, forges: tuple[str, ...], watched_on: list[str]
) -> None:
    """Mutant: watch one forge only and a merge on the other is never found without an audit."""
    hosts = tuple(MagicMock(spec=CodeHostBackend, forge=forge) for forge in forges)
    backend = dataclasses.replace(_backend(host_count=1), hosts=hosts)

    with patch("teatree.loop.domain_ship_jobs.forge_for_repo_slug", return_value=serves):
        detectors = _detectors(backend)

    assert [detector.host.forge for detector in detectors] == watched_on


def test_a_repo_without_an_unambiguous_host_skips_only_its_detector(caplog: pytest.LogCaptureFixture) -> None:
    """Mutant: raise at build time and the whole ship loop is skipped for every overlay."""
    backend = _backend(host_count=2)
    with caplog.at_level(logging.WARNING, logger="teatree.loop.domain_ship_jobs"):
        jobs = _ship_jobs(backend)
    assert jobs
    assert not any(isinstance(job.scanner, UnauditedMergeScanner) for job in jobs)
    assert "no unambiguous code host for acme/widget" in caplog.text


def test_an_unresolvable_watch_scope_leaves_the_rest_of_the_ship_loop_intact(caplog: pytest.LogCaptureFixture) -> None:
    """Mutant: let the scope read raise and the PR sweep that merges is skipped with it."""
    backend = _backend(host_count=1)
    with (
        patch("teatree.loop.domain_ship_jobs.owned_repo_slugs", side_effect=RuntimeError("overlay hook broke")),
        caplog.at_level(logging.ERROR, logger="teatree.loop.domain_ship_jobs"),
    ):
        jobs = _ship_jobs_for_overlay(backend, all_backends=(backend,))
    assert jobs
    assert not any(isinstance(job.scanner, UnauditedMergeScanner) for job in jobs)
    assert "cannot resolve the watch scope for example" in caplog.text
