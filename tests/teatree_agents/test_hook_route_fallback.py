from teatree.agents.harness_dispatch import resolve_dispatch_harness
from teatree.core.models import Task
from teatree.loop.transient_requeue import requeue_transient_failed
from tests._h3_hook_kit import TwoCandidateRouteCase, discovery_failing, without_hook
from tests._repeat_window_kit import before_the_repeat_window
from tests._routed_dispatch_kit import PHASE, ROUTE_SKILL

SCHEMA_REFUSED = "Agent result contains unexpected keys: bogus"
WORK_REFUSED = "landing_unverified: work never landed"


class TestRouteFallbackHooks(TwoCandidateRouteCase):
    def dispatched_index(self) -> int | None:
        return resolve_dispatch_harness(self.task, phase=PHASE, skills=[ROUTE_SKILL]).route_candidate_index

    def requeue_after_budget_is_spent(self) -> int:
        # Two identical refusals stall the ordinary sweep; the older is outside the window, so the kind's bound is unspent.
        self.fail_on_first_candidate(WORK_REFUSED, ended_at=before_the_repeat_window())
        self.fail_on_first_candidate(WORK_REFUSED)
        self.task.fail(reason=WORK_REFUSED, by_holder=True)
        return requeue_transient_failed()

    def test_a_schema_refusal_excludes_its_candidate_for_the_task(self) -> None:
        self.fail_on_first_candidate(SCHEMA_REFUSED)

        assert self.dispatched_index() == 1

    def test_without_the_hook_only_the_shipped_failure_kinds_exclude_a_candidate(self) -> None:
        self.fail_on_first_candidate(SCHEMA_REFUSED)

        with without_hook("route_fallback"):
            assert self.dispatched_index() == 0

    def test_a_work_refusal_reopens_the_failed_task_past_the_retry_budget(self) -> None:
        assert self.requeue_after_budget_is_spent() == 1
        assert Task.objects.get(pk=self.task.pk).status == Task.Status.PENDING

    def test_without_the_hook_the_retry_budget_halts_the_failed_task(self) -> None:
        with without_hook("requeue"):
            assert self.requeue_after_budget_is_spent() == 0
        assert Task.objects.get(pk=self.task.pk).status == Task.Status.FAILED

    def test_failing_overlay_discovery_leaves_core_to_route_and_retry(self) -> None:
        self.fail_on_first_candidate(SCHEMA_REFUSED)

        with discovery_failing():
            assert self.dispatched_index() == 0
            assert self.requeue_after_budget_is_spent() == 0
