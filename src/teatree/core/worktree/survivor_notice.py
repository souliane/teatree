"""One owner-visible notice when a completed run leaves its checkout occupied."""

from pathlib import Path
from typing import TypedDict, cast

from teatree.core.modelkit.answer_text import option_label
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import Task, TaskAttempt
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.task_cancel_source import CANCELLED_ROW, cancel_source
from teatree.core.models.task_checkout import task_checkout_path
from teatree.core.models.task_claim import claim_generation
from teatree.core.models.worktree_occupancy import _worktree_at, occupancy_holder, task_holder_id
from teatree.core.notify import NotifyKind, notify_user
from teatree.core.worktree.cancel_processes import StopResult, stop_recorded_writers

_STOP_QUESTION = "Should the verified child writers be stopped?"
MARKER_PREFIX = "checkout-exit-held:"


class WriterProcess(TypedDict):
    pid: int
    start_ticks: int


class WriterSnapshot(TypedDict):
    namespace: str
    claim_generation: str
    processes: list[WriterProcess]


def _current_writer_snapshot(task: Task, attempt: TaskAttempt | None) -> WriterSnapshot | None:
    if attempt is None or not isinstance(attempt.result, dict):
        return None
    snapshot = attempt.result.get("surviving_writers")
    generation = claim_generation(task)
    if (
        not isinstance(snapshot, dict)
        or not generation
        or snapshot.get("claim_generation") != generation
        or not isinstance(snapshot.get("namespace"), str)
        or not isinstance(snapshot.get("processes"), list)
    ):
        return None
    processes = snapshot["processes"]
    if not processes or any(
        not isinstance(entry, dict) or type(entry.get("pid")) is not int or type(entry.get("start_ticks")) is not int
        for entry in processes
    ):
        return None
    return cast("WriterSnapshot", snapshot)


def page_surviving_checkout(task: Task, *, holder_session: str) -> None:
    from teatree.core.models.owner_card_subject import ticket_named

    key = f"{MARKER_PREFIX}{task.pk}:{holder_session}"
    cancelled_by_agent = Task.objects.filter(CANCELLED_ROW, pk=task.pk).exists() and cancel_source(task) == "agent"
    candidates = TaskAttempt.objects.filter(task=task, result__has_key="surviving_writers").order_by("-pk").first()
    if cancelled_by_agent and _current_writer_snapshot(task, candidates) is not None:
        card = QuestionCard(
            decision=AdminDecision.IRREVERSIBLE,
            checked=(
                "An agent cancelled the task.",
                "The runner still sees processes in its checkout.",
                "No process has been signalled.",
            ),
            blocker="Stopping live processes needs the owner's decision.",
            why="The checkout stays occupied while those processes remain.",
            options=(
                CardOption(
                    "Keep checkout held", "Leave the processes running and the checkout reserved.", recommended=True
                ),
                CardOption("Stop verified writers", "Approve stopping runner children with open checkout writes."),
            ),
        )
        DeferredQuestion.record(_STOP_QUESTION, dedupe_marker=key, task_session=task.session, card=card, step_task=task)
        return
    notify_user(
        f"{ticket_named(task.ticket)} stays occupied after its run exited: "
        "processes it started still run in its checkout.",
        kind=NotifyKind.INFO,
        idempotency_key=key,
        audience=NotifyAudience.ADMIN_ESCALATION,
    )


def stop_writers_on_answer(question: DeferredQuestion) -> bool:
    """The answer applier: whichever surface answered, an admin's stop is carried out once and any other is taken."""
    apply_stop_answer(question)
    return True


def apply_stop_answer(question: DeferredQuestion) -> StopResult:
    from teatree.core.models.owner_card_subject import ticket_named

    if (
        option_label(question.answer_text) != "Stop verified writers"
        or not question.answered_by_an_admin
        or not question.dedupe_marker.startswith(MARKER_PREFIX)
    ):
        return StopResult()
    target = _stop_target(question)
    if target is None:
        return StopResult()
    task, path = target
    attempt = TaskAttempt.objects.filter(task=task, result__has_key="surviving_writers").order_by("-pk").first()
    snapshot = _current_writer_snapshot(task, attempt)
    if snapshot is None:
        return StopResult()
    candidates = tuple((entry["pid"], entry["start_ticks"]) for entry in snapshot["processes"])
    result = stop_recorded_writers(Path(path), candidates, snapshot["namespace"])
    if result.refused:
        notify_user(
            f"The processes in the checkout of {ticket_named(task.ticket)} were not stopped: {result.refused}",
            kind=NotifyKind.INFO,
            idempotency_key=f"checkout-stop-refused:{question.pk}",
            audience=NotifyAudience.ADMIN_ESCALATION,
        )
    return result


def _stop_target(question: DeferredQuestion) -> tuple[Task, str] | None:
    _, _, identity = question.dedupe_marker.partition(MARKER_PREFIX)
    task_id, separator, holder_session = identity.partition(":")
    if not separator or not task_id.isdigit():
        return None
    task = Task.objects.filter(CANCELLED_ROW, pk=int(task_id)).first()
    if task is None or cancel_source(task) != "agent":
        return None
    path = task_checkout_path(task)
    worktree = _worktree_at(task.ticket, path) if path else None
    held = occupancy_holder(worktree) if worktree is not None else None
    if held is None or held.holder != task_holder_id(task) or held.holder_session != holder_session:
        return None
    return task, path
