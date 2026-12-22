"""The ambient subscription login is the only one a test host has: an open plan window spends it."""

from datetime import timedelta

from django.utils import timezone

from teatree.core.models import TaskAttempt, UsageWindowState
from teatree.llm.anthropic_limits import LimitCause


def spend_the_ambient_login() -> UsageWindowState:
    return UsageWindowState.record_limit(
        lane=TaskAttempt.Lane.SUBSCRIPTION,
        cause=LimitCause.SUBSCRIPTION_WEEKLY.value,
        resets_at=timezone.now() + timedelta(days=7),
    )
