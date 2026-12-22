"""``t3 <overlay> tasks cancel`` and ``tasks retire-irrelevant`` — the two verbs that take an open task off the queue.

Factored out of ``tasks.py`` as a :class:`TaskRetireCommands` mixin, the ``DreamGapCommands``
shape: django-typer collects ``@command`` methods from every ``TyperCommand`` base in the MRO.
"""

from typing import Annotated

import typer
from django_typer.management import TyperCommand, command

from teatree.core.factory.task_relevance import irrelevance_reason, irrelevant_open_tasks
from teatree.core.factory.task_relevance_health import superseded_counts
from teatree.core.factory.task_retirement import Outcome, Retirement, plan_retirement, retire_irrelevant
from teatree.core.management.commands.owner_action_auth import direct_owner_action
from teatree.core.models import Task
from teatree.core.models.task_cancel_source import CancelWithoutReasonError, record_cancel
from teatree.utils.stdin_text import text_or_stdin


def _line(retirement: Retirement) -> str:
    task = retirement.task
    return (
        f"  task {task.pk}  ticket {task.ticket_id}  {task.phase}  {retirement.outcome}: "
        f"{retirement.reason}  next step: {retirement.next_step}"
    )


def _total(retirements: list[Retirement], *, apply: bool) -> str:
    retired = sum(item.outcome is Outcome.RETIRED for item in retirements)
    kept = sum(item.kept for item in retirements)
    verb = "retired" if apply else "would retire"
    return f"{verb} {retired}, kept {kept} of {len(retirements)} open task(s) failing the relevance rule"


class TaskRetireCommands(TyperCommand):
    @command(name="retire-irrelevant")
    def retire_irrelevant_tasks(
        self,
        *,
        dry_run: Annotated[bool, typer.Option("--dry-run", help="List what would be retired; write nothing.")] = False,
        apply: Annotated[bool, typer.Option("--apply", help="Retire the listed tasks.")] = False,
    ) -> None:
        """Retire every open task the relevance rule rejects; a claimed row and unpushed coding work are kept."""
        if dry_run == apply:
            self.stderr.write("Pass exactly one of --dry-run or --apply.")
            raise SystemExit(1)
        retirements = []
        for task in irrelevant_open_tasks().select_related("ticket").order_by("pk"):
            cause = irrelevance_reason(task)
            if cause is None:
                continue
            retirements.append(retire_irrelevant(task, cause=cause) if apply else plan_retirement(task, cause=cause))
        for retirement in retirements:
            self.stdout.write(_line(retirement))
        self.stdout.write(_total(retirements, apply=apply))
        self.stdout.write(superseded_counts().line)

    @command()
    def cancel(
        self,
        task_id: int,
        *,
        confirm: bool = False,
        reason: Annotated[
            str,
            typer.Option(help="Why the task is cancelled, required (e.g. 'superseded by !42')."),
        ] = "",
        stop: Annotated[bool, typer.Option("--stop", help="The work stops: nothing carries it on.")] = False,
        replaced_by: Annotated[
            int | None, typer.Option("--replaced-by", help="The task that takes this one's place.")
        ] = None,
    ) -> None:
        """Cancel a pending or (with --confirm) claimed task, driving it to FAILED.

        Exactly one of ``--stop`` and ``--replaced-by <task>`` says what the cancel means; the
        attempt row records it with ``--reason``, so the cancel is never read as a crash
        and the ladder never carries on a step that was stopped or replaced.
        """
        reason = text_or_stdin(reason)
        from django.db import transaction

        if stop == (replaced_by is not None):
            self.stderr.write("Say what the cancel means: exactly one of --stop or --replaced-by <task id>.")
            raise SystemExit(1)
        if replaced_by is not None and not Task.objects.filter(pk=replaced_by).exists():
            self.stderr.write(f"Task {replaced_by} not found: --replaced-by names the task that takes over.")
            raise SystemExit(1)

        try:
            with transaction.atomic():
                try:
                    task = Task.objects.select_for_update().get(pk=task_id)
                except Task.DoesNotExist:
                    self.stderr.write(f"Task {task_id} not found.")
                    raise SystemExit(1) from None

                if task.status == Task.Status.CLAIMED and not confirm:
                    self.stderr.write(f"Task {task_id} is currently claimed. Pass --confirm to cancel it.")
                    raise SystemExit(1)

                if task.status in Task.Status.terminal():
                    self.stderr.write(f"Task {task_id} already finished ({task.status}).")
                    raise SystemExit(1)

                record_cancel(task, reason, source="owner" if direct_owner_action() else "agent", successor=replaced_by)
        except CancelWithoutReasonError as refusal:
            self.stderr.write(str(refusal))
            raise SystemExit(1) from refusal
        self.stdout.write(f"Task {task_id} cancelled.")
