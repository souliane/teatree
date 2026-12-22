from unittest.mock import MagicMock

from django.test import TestCase

from teatree.core.backend_factory import OverlayBackends
from teatree.loop.domain_jobs import _ship_jobs_for_overlay
from teatree.loop.scanners.mr_triage_scan import MrTriageScanner
from teatree.loop.scanners.my_prs import MyPrsScanner
from teatree.loop.scanners.my_prs_ci import MAX_READS_PER_TICK, BoundedCiEnricher


def _shared_enricher(overlay: str) -> BoundedCiEnricher:
    backend = OverlayBackends(name=overlay, hosts=(MagicMock(),), identities=("the-owner",))

    scanners = [job.scanner for job in _ship_jobs_for_overlay(backend, all_backends=(backend,))]

    readers = [scanner for scanner in scanners if isinstance(scanner, MyPrsScanner | MrTriageScanner)]
    enrichers = {id(scanner.ci_enricher): scanner.ci_enricher for scanner in readers}
    assert {type(scanner) for scanner in readers} == {MyPrsScanner, MrTriageScanner}
    assert len(enrichers) == 1
    [enricher] = enrichers.values()
    assert isinstance(enricher, BoundedCiEnricher)
    return enricher


class TestEveryOpenMergeRequestGetsItsCiReadEachTick(TestCase):
    def test_the_ship_scanners_share_one_enricher_sized_for_the_open_listing(self) -> None:
        assert _shared_enricher("t3-teatree").max_per_tick == 40

    def test_another_overlay_keeps_the_core_budget(self) -> None:
        assert MAX_READS_PER_TICK != 40
        assert _shared_enricher("t3-another").max_per_tick == MAX_READS_PER_TICK
