from typing import Annotated

import typer
from django.core.management.base import CommandError
from django_typer.management import TyperCommand

from teatree.core.worker_handover import HandoverRefusedError, WorkerHandover
from teatree.generation import current_generation
from teatree.loop.drain import DEFAULT_DRAIN_TIMEOUT_SECONDS
from teatree.utils.stdin_text import text_or_stdin

_ACTIONS = frozenset(
    {
        "prepare",
        "status",
        "standby",
        "active",
        "abort",
        "reinstate",
        "check-schema",
        "quiesce-candidate",
        "resume-candidate",
    }
)
_WITH_REASON = frozenset({"abort", "reinstate"})
_METHODS = {"check-schema": "check_schema"}


class Command(TyperCommand):
    help = "Control a prepared worker generation hand-over and refuse unsafe schema hand-back."

    def handle(
        self,
        action: str,
        *,
        current: Annotated[str, typer.Option("--current")] = "",
        candidate: Annotated[str, typer.Option("--candidate")] = "",
        timeout: Annotated[int, typer.Option("--timeout", min=0)] = DEFAULT_DRAIN_TIMEOUT_SECONDS,
        reason: Annotated[str, typer.Option("--reason")] = "candidate deployment failed",
    ) -> None:
        reason = text_or_stdin(reason)
        if action == "current":
            self.stdout.write(current_generation() or "")
            return
        if action not in _ACTIONS:
            msg = f"unknown hand-over action {action!r}"
            raise CommandError(msg)
        try:
            handover = WorkerHandover(current, candidate)
            if action == "status":
                self.stdout.write("\n".join(handover.status()))
            elif action == "quiesce-candidate":
                self.stdout.write(f"candidate_state={handover.quiesce_candidate()}")
            elif action == "resume-candidate":
                self.stdout.write(f"candidate_state={handover.resume_candidate()}")
            elif action == "prepare":
                handover.prepare(timeout=timeout)
            elif action in _WITH_REASON:
                getattr(handover, action)(reason)
            else:
                getattr(handover, _METHODS.get(action, action))()
        except HandoverRefusedError as exc:
            raise CommandError(str(exc)) from exc
