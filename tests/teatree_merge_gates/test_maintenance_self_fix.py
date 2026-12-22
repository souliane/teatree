"""Maintenance carries our own fix to its merge: review, request and merge run; colleague review and intake do not."""

from unittest.mock import MagicMock

from django.test import TestCase, override_settings

from teatree.approvals.owner_reviewer import OwnerReviewerScanner
from teatree.colleague_review.review_rerequest import ReviewReRequestScanner
from teatree.core.backend_factory import OverlayBackends
from teatree.core.models import Loop, Mode, ModeOverride, ModeSchedule
from teatree.loop.domain_jobs import _followup_jobs_for_overlay, jobs_for_domain
from teatree.loop.job_identity import Domain
from teatree.loops.enable_verdict import loop_admits
from teatree.loops.preset_seed import seed_default_presets_and_schedules
from teatree.loops.seed import seed_default_loops_and_prompts
from teatree.merge_gates.own_mr_merge import OwnMrMergeScanner
from teatree.seam_default.overlay import DefaultOverlay

_OVERLAY = "t3-teatree"


def _review_backend() -> MagicMock:
    backend = MagicMock()
    backend.name = _OVERLAY
    backend.overlay.get_followup_repos.return_value = ["example-group/tooling/billingapi"]
    backend.overlay.config.get_github_token.return_value = ""
    backend.hosts = (MagicMock(),)
    return backend


@override_settings(USE_TZ=True)
class TestMaintenanceCarriesAFactoryFixToItsMerge(TestCase):
    def setUp(self) -> None:
        ModeOverride.objects.all().delete()
        Mode.objects.all().delete()
        ModeSchedule.objects.all().delete()
        Loop.objects.all().delete()
        seed_default_loops_and_prompts()
        seed_default_presets_and_schedules()

    def _under(self, preset: str) -> None:
        ModeOverride.objects.set_override(preset, reason="test posture")

    def _followup_types(self, preset: str) -> set[type]:
        self._under(preset)
        backend = OverlayBackends(
            name=_OVERLAY,
            hosts=(MagicMock(),),
            messaging=MagicMock(),
            identities=("the-owner",),
            overlay=DefaultOverlay(),
        )
        return {type(job.scanner) for job in _followup_jobs_for_overlay(backend)}

    def _review_scanners(self, preset: str) -> list[object]:
        self._under(preset)
        backend = _review_backend()
        return [job.scanner for job in jobs_for_domain(Domain.REVIEW, backend, all_backends=(backend,))]

    def test_the_loops_that_carry_a_fix_run_and_the_intake_loops_do_not(self) -> None:
        self._under("maintenance")

        assert {loop: loop_admits(loop) for loop in ("dispatch", "ship", "review", "followup")} == dict.fromkeys(
            ("dispatch", "ship", "review", "followup"), True
        )
        assert {loop: loop_admits(loop) for loop in ("issue_implementer", "tickets")} == {
            "issue_implementer": False,
            "tickets": False,
        }

    def test_the_followup_loop_reaches_the_merge_of_our_own_merge_requests(self) -> None:
        assert OwnMrMergeScanner in self._followup_types("maintenance")

    def test_colleague_facing_followup_work_stays_held_and_our_own_review_request_runs(self) -> None:
        held = {OwnerReviewerScanner}

        assert held <= self._followup_types("present"), "the control built none of the held scanners"
        assert not held & self._followup_types("maintenance")
        assert ReviewReRequestScanner in self._followup_types("maintenance")

    def test_review_runs_our_own_self_review_and_holds_colleague_review(self) -> None:
        maintenance = self._review_scanners("maintenance")

        assert {type(scanner).colleague_action for scanner in maintenance} == {"own_mr_replies"}
        assert "reviewer_prs" in {scanner.name for scanner in self._review_scanners("present")}
