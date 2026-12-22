"""Architectural review receipts: logged on the health surface, never sent to the owner's DM."""

from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models.task import Task
from teatree.core.notify import NotifyKind, notify_user
from teatree.core.review.architectural_review_measurement import review_measurement_receipt
from teatree.url_classify import first_pr_url

FAILED_NOTICE_LIMIT = 400


def announce_completed(task: Task, summary: str) -> None:
    url = first_pr_url(summary)
    outcome = f"PR: {url}" if url else "No pull request URL was reported."
    notify_user(
        f"Architectural review for {task.ticket.overlay} completed. {outcome} {review_measurement_receipt(task)}",
        kind=NotifyKind.INFO,
        audience=NotifyAudience.INTERNAL,
        idempotency_key=f"architectural-review:completed:{task.pk}",
    )


def announce_failed(task: Task, reason: str) -> None:
    text = f"Architectural review for {task.ticket.overlay} failed: {reason.rstrip('.')}."
    notify_user(
        text if len(text) <= FAILED_NOTICE_LIMIT else f"{text[: FAILED_NOTICE_LIMIT - 1]}…",
        kind=NotifyKind.INFO,
        audience=NotifyAudience.INTERNAL,
        idempotency_key=f"architectural-review:failed:{task.pk}",
    )


def announce_held(task: Task, reason: str, *, hold_kind: str) -> None:
    notify_user(
        f"Architectural review for {task.ticket.overlay} is held: {reason}.",
        kind=NotifyKind.INFO,
        audience=NotifyAudience.INTERNAL,
        idempotency_key=f"architectural-review:held:{task.pk}:{hold_kind}",
    )
