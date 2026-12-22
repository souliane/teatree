"""A held route candidate parks the task until it can retry, and the notice names the refused account."""

from datetime import timedelta
from unittest.mock import patch

import django.test
from django.utils import timezone

from teatree.agents.harness_registry import HarnessRejection
from teatree.agents.route_hold_park import park_on_timed_rejections
from teatree.core.models import LIMIT_PARKED_PREFIX, Task, TaskAttempt
from teatree.llm.anthropic_limits import LimitCause, LimitMatch
from tests.teatree_agents.test_usage_window import _claimed_task


class TestTimedRouteRejections(django.test.TestCase):
    def test_weekly_limit_remains_parkable_after_two_route_holds(self) -> None:
        task = _claimed_task()
        for _ in range(2):
            TaskAttempt.objects.create(task=task, exit_code=1, error=f"{LIMIT_PARKED_PREFIX}route hold auth")
        retry_at = timezone.now() + timedelta(hours=3)
        rejection = HarnessRejection(
            "claude_sdk", LimitMatch("weekly limit", LimitCause.SUBSCRIPTION_WEEKLY).as_reason(), retry_at, held=True
        )

        attempt = park_on_timed_rejections(task, [rejection])

        assert attempt is not None
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert task.not_before == retry_at

    def test_capped_auth_hold_yields_to_a_later_usage_window(self) -> None:
        task = _claimed_task()
        for _ in range(2):
            TaskAttempt.objects.create(task=task, exit_code=1, error=f"{LIMIT_PARKED_PREFIX}route hold auth")
        now = timezone.now()
        auth = HarnessRejection("first", "authentication failed", now + timedelta(hours=1), held=True)
        weekly = HarnessRejection(
            "second",
            LimitMatch("weekly limit", LimitCause.SUBSCRIPTION_WEEKLY).as_reason(),
            now + timedelta(hours=3),
            held=True,
        )

        attempt = park_on_timed_rejections(task, [auth, weekly])

        assert attempt is not None
        task.refresh_from_db()
        assert task.not_before == weekly.retry_at
        assert attempt.error.startswith(f"{LIMIT_PARKED_PREFIX}route window")

    def test_capped_auth_hold_without_another_window_returns_none(self) -> None:
        task = _claimed_task()
        for _ in range(2):
            TaskAttempt.objects.create(task=task, exit_code=1, error=f"{LIMIT_PARKED_PREFIX}route hold auth")

        attempt = park_on_timed_rejections(
            task, [HarnessRejection("first", "authentication failed", timezone.now() + timedelta(hours=1), held=True)]
        )

        assert attempt is None


class TestARouteHoldNamesTheAccountItsRefusalCameFrom(django.test.TestCase):
    def test_the_notice_names_the_login_the_held_candidate_was_refused_on(self) -> None:
        task = _claimed_task()
        refused = "provider_access_denied: http 403 — the provider REFUSED the key"
        TaskAttempt.objects.create(task=task, exit_code=1, error=refused, account="acct/refused/oauth")
        TaskAttempt.objects.create(task=task, exit_code=1, error="an unrelated crash", account="acct/other/oauth")
        rejection = HarnessRejection("claude_sdk", refused, timezone.now() + timedelta(hours=1), held=True)

        with patch("teatree.agents.usage_window.announce_park") as announced:
            attempt = park_on_timed_rejections(task, [rejection])

        assert attempt is not None
        assert attempt.account == ""
        assert announced.call_args.kwargs["account"] == "acct/refused/oauth"
