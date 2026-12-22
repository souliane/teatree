"""A failure time the per-kind retry bound no longer counts, while the lifetime phase budget still does."""

from datetime import datetime, timedelta

from django.utils import timezone

from teatree.core.modelkit.task_failure_taxonomy import FAILURE_REPEAT_WINDOW


def before_the_repeat_window() -> datetime:
    return timezone.now() - FAILURE_REPEAT_WINDOW - timedelta(hours=1)
