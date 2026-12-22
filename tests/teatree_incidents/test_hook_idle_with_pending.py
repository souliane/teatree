from unittest.mock import patch

from django.test import TestCase

from teatree.core.overlay_loader import get_overlay
from teatree.incidents.idle_with_pending import IdleWithPendingScanner
from teatree.loop.domain_jobs import _global_dispatch_jobs, jobs_for_domain
from teatree.loop.job_identity import Domain
from teatree.seam_default.credentials import FACTORY_OVERLAY


def _idle_jobs(jobs: list) -> list:
    return [job for job in jobs if isinstance(job.scanner, IdleWithPendingScanner)]


class TestTheIdleFactoryCardRunsOnTheDispatchTick(TestCase):
    def test_the_dispatch_domain_carries_it_once_for_the_overlay_that_owns_it_after_the_global_set(self) -> None:
        jobs = jobs_for_domain(Domain.DISPATCH)

        assert [job.overlay for job in _idle_jobs(jobs)] == [FACTORY_OVERLAY]
        assert isinstance(jobs[-1].scanner, IdleWithPendingScanner)

    def test_the_always_on_global_set_does_not_carry_it(self) -> None:
        assert _idle_jobs(_global_dispatch_jobs()) == []

    def test_without_the_hook_the_dispatch_domain_is_the_global_set_alone(self) -> None:
        with patch.object(get_overlay(FACTORY_OVERLAY), "dispatch_scanners", None):
            jobs = jobs_for_domain(Domain.DISPATCH)
            global_set = _global_dispatch_jobs()

        assert _idle_jobs(jobs) == []
        assert [type(job.scanner) for job in jobs] == [type(job.scanner) for job in global_set]
