"""A finished coordinating task or turn wakes the Slack answer cycle, so a held message is not left to the cadence."""

from importlib import import_module
from typing import cast

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from teatree.core.coordinator_turn import coordinating_turn_ended
from teatree.core.modelkit.phases import is_coordinating
from teatree.core.models import Task


def _wake_slack_answer() -> None:
    import_module("teatree.loops.timer_reconciler").wake_slack_answer.enqueue()


@receiver(post_save, sender=Task, dispatch_uid="coordinator_terminal_wake")
def wake_held_messages(
    sender: type,  # noqa: ARG001 — Django signal receiver signature requires sender even when unused
    instance: Task,
    **kwargs: object,
) -> None:
    update_fields = cast("frozenset[str] | None", kwargs.get("update_fields"))
    if kwargs.get("created") or instance.status not in Task.Status.terminal():
        return
    if (update_fields is None or "status" in update_fields) and is_coordinating(instance.phase):
        transaction.on_commit(_wake_slack_answer, robust=True)


@receiver(coordinating_turn_ended, dispatch_uid="coordinator_turn_wake")
def wake_messages_held_behind_a_turn(**_kwargs: object) -> None:
    _wake_slack_answer()
