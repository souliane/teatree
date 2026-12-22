# test-path: cross-cutting — drives the requeue write window through the loop, the claim path and dispatch.
from contextlib import nullcontext
from unittest.mock import patch

from django.test import TransactionTestCase
from django.utils import timezone

from teatree.agents.harness_dispatch import _skill_route_selection
from teatree.core.managers_task_claim import redispatch_window
from teatree.core.models import ConfigSetting, Session, Task, TaskAttempt, Ticket
from teatree.loop import config_self_repair
from teatree.loop.transient_requeue import requeue_transient_failed
from teatree.loop.transient_requeue_disposal import _review_target_dead
from tests._h3_hook_kit import OVERLAY_NAME, TwoCandidateRouteCase, discovery_failing, without_hook
from tests._row_lock import assert_no_row_locked

WORK_REFUSED = "landing_unverified: work never landed"
FORGE_READ = "teatree.backends.loader.pr_is_merged_or_closed"
CONFIG_BREACH = (
    "agent_harness_provider='openai_compatible' is not valid under agent_harness='claude_sdk'; "
    "valid: api_key, subscription_oauth"
)


class TestRequeueWriteWindowHooks(TwoCandidateRouteCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch("teatree.core.managers_task_claim.claim_admission_block_reason", return_value=""))

    def order_of_probe_and_window(self) -> list[str]:
        events: list[str] = []

        def select(*args: object, **kwargs: object) -> object:
            events.append("route probe")
            return _skill_route_selection(*args, **kwargs)

        def window() -> object:
            events.append("write window")
            return redispatch_window()

        self.fail_on_first_candidate(WORK_REFUSED)
        self.task.fail(reason=WORK_REFUSED, by_holder=True)
        with (
            patch("teatree.agents.harness_dispatch._skill_route_selection", side_effect=select),
            patch("teatree.loop.transient_requeue.redispatch_window", side_effect=window),
        ):
            requeue_transient_failed()
        return events

    def review_task(self) -> Task:
        ticket = Ticket.objects.create(
            overlay=OVERLAY_NAME,
            role=Ticket.Role.REVIEWER,
            state=Ticket.State.WORK_STARTED,
            issue_url="https://gitlab.com/example/project/-/merge_requests/1",
        )
        return Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket), phase="review", status=Task.Status.FAILED
        )

    def test_the_route_probe_runs_before_the_write_window_opens(self) -> None:
        assert self.order_of_probe_and_window() == ["route probe", "write window"]

    def test_without_the_hook_the_sweep_opens_the_write_window_and_probes_nothing(self) -> None:
        with without_hook("requeue"):
            assert self.order_of_probe_and_window() == ["write window"]

    def test_the_sweep_reads_a_live_review_once_and_before_the_write_window(self) -> None:
        self.review_task()
        events: list[str] = []

        def forge_read(url: str) -> bool:
            events.append("forge read")
            return False

        def window() -> object:
            events.append("write window")
            return redispatch_window()

        with (
            patch(FORGE_READ, side_effect=forge_read),
            patch("teatree.loop.transient_requeue.redispatch_window", side_effect=window),
        ):
            requeue_transient_failed()

        assert events == ["forge read", "write window"]

    def test_a_dead_review_reads_the_same_with_and_without_the_hook(self) -> None:
        task = self.review_task()
        coding = Task.objects.create(
            ticket=task.ticket, session=task.session, phase="coding", status=Task.Status.FAILED
        )

        for hooked in (True, False):
            with self.subTest(hooked=hooked), nullcontext() if hooked else without_hook("requeue"):
                with patch(FORGE_READ, return_value=True) as forge:
                    assert _review_target_dead(task) is True
                forge.assert_called_once_with(task.ticket.issue_url)

                with patch(FORGE_READ, return_value=True) as forge:
                    assert _review_target_dead(coding) is False
                forge.assert_not_called()

    def test_failing_overlay_discovery_leaves_core_to_run_the_sweep(self) -> None:
        task = self.review_task()

        with discovery_failing(), patch(FORGE_READ, return_value=True):
            requeue_transient_failed()

        assert Task.objects.get(pk=task.pk).status == Task.Status.COMPLETED


class TestTheHarnessRegistryReadStaysOutsideTheWriteWindow(TransactionTestCase):
    def setUp(self) -> None:
        self.enterContext(patch("teatree.core.managers_task_claim.claim_admission_block_reason", return_value=""))
        self.registry_reads = 0
        read = config_self_repair._registry_valid_providers

        def read_with_every_row_free() -> dict[str, frozenset[str]]:
            assert_no_row_locked(Task._meta.db_table, Ticket._meta.db_table, ConfigSetting._meta.db_table)
            self.registry_reads += 1
            return read()

        self.enterContext(
            patch.object(config_self_repair, "_registry_valid_providers", side_effect=read_with_every_row_free)
        )

    def test_the_registry_is_read_while_every_row_is_free_for_another_session(self) -> None:
        ticket = Ticket.objects.create(overlay=OVERLAY_NAME, role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
        task = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding", status=Task.Status.FAILED
        )
        TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error=CONFIG_BREACH)

        assert requeue_transient_failed() == 1

        assert Task.objects.get(pk=task.pk).status == Task.Status.PENDING
        assert ConfigSetting.objects.get_effective("agent_harness") == "pydantic_ai"
        assert self.registry_reads == 1
