"""Saving tasks in a test's setup without the admission walk that every task save runs."""

from collections.abc import Iterator
from contextlib import contextmanager

from django.db.models.signals import post_save

from teatree.core.models import Task
from teatree.core.signals import _auto_enqueue_task

_RECEIVER_UID = "auto_enqueue_task"


@contextmanager
def tasks_saved_without_admission_walk() -> Iterator[None]:
    post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid=_RECEIVER_UID)
    try:
        yield
    finally:
        post_save.connect(_auto_enqueue_task, sender=Task, dispatch_uid=_RECEIVER_UID)
