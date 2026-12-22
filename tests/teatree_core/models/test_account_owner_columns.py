from django.db.migrations.loader import MigrationLoader
from django.test import TestCase
from django.utils import timezone

from teatree.agents.skill_routing import (
    QUOTA_AUTH_HOLD,
    RouteAvailabilityScope,
    clear_route_availability_cache,
    record_route_unavailable,
    route_availability,
)
from teatree.config.agent_spawn import AgentRouteCandidate
from teatree.core.models import AgentRouteAvailability, Session, Task, TaskAttempt, Ticket


class TestRollingUpgrade(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create()
        self.session = Session.objects.create(ticket=self.ticket)
        self.task = Task.objects.create(ticket=self.ticket, session=self.session)
        self.previous = MigrationLoader(None).project_state([("core", "0016_pending_result_effects")]).apps

    def test_the_previous_image_can_still_queue_a_task(self) -> None:
        queued = self.previous.get_model("core", "Task").objects.create(
            ticket_id=self.ticket.pk, session_id=self.session.pk
        )

        assert Task.objects.get(pk=queued.pk).account_owner == ""

    def test_the_previous_image_can_still_record_an_attempt(self) -> None:
        attempt = self.previous.get_model("core", "TaskAttempt").objects.create(
            task_id=self.task.pk, ended_at=timezone.now()
        )

        current = TaskAttempt.objects.get(pk=attempt.pk)
        assert (current.account_owner, current.account_kind) == ("", "")

    def test_the_previous_image_can_still_hold_a_route(self) -> None:
        now = timezone.now()
        hold = self.previous.get_model("core", "AgentRouteAvailability").objects.create(
            harness="sample", model="standard", unavailable_reason="api_error_status=429", observed_at=now, retry_at=now
        )

        assert AgentRouteAvailability.objects.get(pk=hold.pk).unavailable_reason == "api_error_status=429"

    def test_a_previous_writer_does_not_update_an_account_scoped_route_hold(self) -> None:
        self.addCleanup(clear_route_availability_cache)
        candidate = AgentRouteCandidate("sample", "standard")
        personal = RouteAvailabilityScope("", account_owner="github:operator")
        record_route_unavailable(personal, candidate, "personal quota", retry_after=QUOTA_AUTH_HOLD)
        now = timezone.now()
        _, created = self.previous.get_model("core", "AgentRouteAvailability").objects.update_or_create(
            harness="sample",
            model="standard",
            overlay="",
            provider="",
            phase="",
            defaults={"unavailable_reason": "shared hold", "observed_at": now, "retry_at": now + QUOTA_AUTH_HOLD},
        )

        clear_route_availability_cache()
        assert created
        assert route_availability(personal, candidate, lambda: None).reason == "personal quota"
        assert route_availability(RouteAvailabilityScope(""), candidate, lambda: None).reason == "shared hold"
