"""``t3 <overlay> tasks split`` — the verb that cuts one ticket into parts."""

from typing import IO, Annotated, cast

import typer
from django_fsm import TransitionNotAllowed
from django_typer.management import TyperCommand, command

from teatree.core.factory.stuck_ticket_halt import record_ticket_halt
from teatree.core.machine_output import emit
from teatree.core.modelkit.git_observations import WorktreeProbeUnverifiableError
from teatree.core.models import Task, TaskPart, Ticket
from teatree.core.models.errors import InvalidTransitionError, QualityGateError, TaskMintRefusedError
from teatree.core.models.task_phase_disposition import advance_coded_ticket
from teatree.core.task_parts.errors import TaskPartError
from teatree.core.task_parts.integrate import integrate_parts
from teatree.core.task_parts.specs import PartSpec
from teatree.core.task_parts.split import split_ticket
from teatree.utils.run import CommandFailedError
from teatree.utils.stdin_text import text_or_stdin


class TaskPartCommands(TyperCommand):
    @command()
    def split(
        self,
        ticket: Annotated[int, typer.Argument(help="Ticket PK (see `ticket_id` in `tasks list`).")],
        *,
        part: Annotated[
            list[str] | None,
            typer.Option("--part", help="name=glob[,glob...]; repeat per part. A tracked file belongs to one part."),
        ] = None,
        note: Annotated[str, typer.Option(help="Extra words every part's brief carries.")] = "",
    ) -> None:
        """Split a ticket into parts: one coding task each, claimable at once, each in its own checkout.

        Every part gets a local branch ``<ticket branch>--part-<name>`` cut from the ticket checkout's head; no
        part branch is ever pushed. The created tasks are JSON on stdout.
        """
        note = text_or_stdin(note)
        try:
            ticket_obj = Ticket.objects.get(pk=ticket)
        except Ticket.DoesNotExist:
            self.stderr.write(f"Ticket {ticket} not found.")
            raise SystemExit(1) from None
        try:
            tasks = split_ticket(ticket_obj, [PartSpec.parse(raw) for raw in part or []], note=note)
        except (TaskPartError, TaskMintRefusedError, CommandFailedError) as refused:
            self.stderr.write(str(refused))
            raise SystemExit(1) from None
        payload = {"ticket_id": ticket_obj.pk, "parts": [_described(task) for task in tasks]}
        self.print_result = False
        self.stderr.write(f"Split ticket {ticket_obj.pk} into {len(tasks)} parts.")
        emit(payload, json_output=True, out=cast("IO[str]", self.stdout), err=cast("IO[str]", self.stderr))

    @command()
    def integrate(
        self,
        ticket: Annotated[int, typer.Argument(help="Ticket PK of a split ticket whose parts are all done.")],
    ) -> None:
        """Merge a split ticket's finished parts into its one branch and move the ticket on.

        Nothing changes when a part is still working, changed a file it does not own, or collides with another
        part or the ticket branch: the reason is printed and the exit code is 1.
        """
        try:
            ticket_obj = Ticket.objects.get(pk=ticket)
        except Ticket.DoesNotExist:
            self.stderr.write(f"Ticket {ticket} not found.")
            raise SystemExit(1) from None
        last = TaskPart.objects.open_for(ticket_obj).order_by("-task_id").first()
        try:
            merged = integrate_parts(ticket_obj)
        except (TaskPartError, CommandFailedError) as refused:
            self.stderr.write(str(refused))
            raise SystemExit(1) from None
        if last is not None:
            try:
                with ticket_obj.read_git_before_completing("coding"):
                    advance_coded_ticket(last.task, ticket_obj)
            except (
                InvalidTransitionError,
                QualityGateError,
                TransitionNotAllowed,
                WorktreeProbeUnverifiableError,
            ) as held:
                record_ticket_halt(ticket_obj, reason=f"the parts are merged and the ticket cannot move on: {held}")
                self.stderr.write(
                    f"The parts are merged and ticket {ticket_obj.pk} waits to move on: {held}. "
                    "It moves on by itself at the next pass once this is settled."
                )
                raise SystemExit(1) from None
        ticket_obj.refresh_from_db()
        self.print_result = False
        payload = {
            "ticket_id": ticket_obj.pk,
            "merged": list(merged.names),
            "head": merged.head,
            "state": ticket_obj.state,
        }
        emit(payload, json_output=True, out=cast("IO[str]", self.stdout), err=cast("IO[str]", self.stderr))


def _described(task: Task) -> dict[str, str | int]:
    part = task.part
    return {"name": part.name, "task_id": task.pk, "branch": part.branch, "checkout": part.worktree.worktree_path}
