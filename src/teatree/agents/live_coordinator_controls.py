"""Which phases the coordinating run may steer, and the database seam the live ingress reads and records through."""

from typing import Protocol

from teatree.core.modelkit.phases import COORDINATING_PHASE, IMPLEMENTING_PHASES

#: Text the coordinating run sends enters only a task that plans or implements; any other phase's actions are gated.
STEERABLE_TARGET_PHASES: frozenset[str] = IMPLEMENTING_PHASES | {"planning"}
TEXT_METHODS = frozenset({"live.steer", "live.follow_up"})
CONTROL_METHODS = TEXT_METHODS | {"live.pause", "live.resume"}


def target_refusal(method: str, task_pk: int, phase: str | None) -> str | None:
    if phase == COORDINATING_PHASE:
        return f"The coordinator's run acts on no coordinating task: task {task_pk} is one"
    if method in TEXT_METHODS and phase not in STEERABLE_TARGET_PHASES:
        steerable = ", ".join(sorted(STEERABLE_TARGET_PHASES))
        return f"The coordinator's run steers only {steerable} tasks: task {task_pk} is in phase {phase}"
    return None


class LiveControls(Protocol):
    def phase(self, task_pk: int) -> str | None: ...

    def asker_may_control(self, coordinator_pk: int) -> bool: ...

    def resume(self, task_pk: int) -> dict[str, object]: ...

    def open_record(self, issuer: int, task_pk: int, verb: str, request: dict[str, object]) -> int: ...

    def settle_record(self, record: int, outcome: str, code: str | None) -> None: ...


class DatabaseControls:
    @staticmethod
    def phase(task_pk: int) -> str | None:
        from teatree.core.models import Task

        return Task.objects.filter(pk=task_pk).values_list("phase", flat=True).first()

    @staticmethod
    def asker_may_control(coordinator_pk: int) -> bool:
        from teatree.agents.coordinator_capabilities import capabilities_for
        from teatree.core.models import Task

        task = Task.objects.filter(pk=coordinator_pk).first()
        return task is not None and capabilities_for(task.slack_answer_context()).controls_live

    @staticmethod
    def resume(task_pk: int) -> dict[str, object]:
        from teatree.core.models import Task
        from teatree.core.models.task_operator_pause import release_operator_pause

        task = Task.objects.filter(pk=task_pk).first()
        code = "unknown_task" if task is None else None if release_operator_pause(task) else "not_paused"
        return {"task": task_pk, "outcome": "rejected" if code else "resumed", "code": code, "mode": "active"}

    @staticmethod
    def open_record(issuer: int, task_pk: int, verb: str, request: dict[str, object]) -> int:
        from teatree.core.models import LiveControlCommand

        text, command_id = request.get("text"), request.get("command_id")
        return LiveControlCommand.objects.create(
            issued_by_id=issuer,
            target_task_pk=task_pk,
            verb=verb.removeprefix("live."),
            text=text if isinstance(text, str) and verb in TEXT_METHODS else "",
            command_id=command_id if isinstance(command_id, str) else "",
        ).pk

    @staticmethod
    def settle_record(record: int, outcome: str, code: str | None) -> None:
        from teatree.core.models import LiveControlCommand

        LiveControlCommand.objects.filter(pk=record).update(outcome=outcome, code=code or "")
