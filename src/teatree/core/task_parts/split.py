from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from django.db import transaction

from teatree.core.models import Session, Task, TaskPart, Ticket, Worktree
from teatree.core.models.plan_decision import refuse_non_work_item_mint, refuse_unplanned_mint
from teatree.core.models.task_enqueue import phase_eligible
from teatree.core.models.ticket_start_record import refuse_unapproved_start
from teatree.core.models.ticket_worktree_checks import dispatch_worktree, worktree_tracked_dirty_path
from teatree.core.task_parts.branches import PART_BRANCH_MARKER, part_branch_name
from teatree.core.task_parts.errors import TaskPartError
from teatree.core.task_parts.specs import PartSpec, globs_cover
from teatree.utils import git
from teatree.utils.git_worktree import remove_unless_git_keeps_it
from teatree.utils.run import CommandFailedError

PART_PHASE = "coding"
PART_SESSION_AGENT = "task-parts"
MIN_PARTS = 2


def overlapping_files(files: Sequence[str], specs: Sequence[PartSpec]) -> dict[str, list[str]]:
    owners = {file: [spec.name for spec in specs if globs_cover(spec.globs, file)] for file in files}
    return {file: names for file, names in owners.items() if len(names) > 1}


def part_checkout_path(ticket_checkout: Path, name: str) -> Path:
    return ticket_checkout.parent / f"{ticket_checkout.name}{PART_BRANCH_MARKER}{name}"


@dataclass(frozen=True, slots=True)
class SplitPlan:
    ticket: Ticket
    ticket_row: Worktree
    specs: tuple[PartSpec, ...]
    base_sha: str

    @property
    def ticket_checkout(self) -> Path:
        return Path(self.ticket_row.worktree_path)

    @classmethod
    def checked(cls, ticket: Ticket, specs: Sequence[PartSpec]) -> "SplitPlan":
        refuse_non_work_item_mint(ticket, phase=PART_PHASE)
        refuse_unplanned_mint(ticket, phase=PART_PHASE)
        refuse_unapproved_start(ticket, phase=PART_PHASE)
        if not phase_eligible(ticket, PART_PHASE):
            msg = f"ticket {ticket.pk} is {ticket.state}: no coding task is due on it"
            raise TaskPartError(msg)
        names = [spec.name for spec in specs]
        if len(specs) < MIN_PARTS:
            msg = "a split needs at least two parts"
            raise TaskPartError(msg)
        if repeated := next((name for name in names if names.count(name) > 1), None):
            msg = f"part {repeated} is given twice"
            raise TaskPartError(msg)
        if open_names := sorted(set(names) & set(TaskPart.objects.open_for(ticket).values_list("name", flat=True))):
            msg = f"part {', '.join(open_names)} is already open on ticket {ticket.pk}"
            raise TaskPartError(msg)
        row = dispatch_worktree(ticket)
        if row is None:
            msg = f"ticket {ticket.pk} has no checkout to cut the parts from"
            raise TaskPartError(msg)
        plan = cls(ticket, row, tuple(specs), _head_of(row))
        plan.refuse_unsafe_cut()
        return plan

    def refuse_unsafe_cut(self) -> None:
        self._refuse_unsafe_tree()
        self._refuse_taken_names()
        self._refuse_overlap()

    def _refuse_unsafe_tree(self) -> None:
        path = str(self.ticket_checkout)
        if (on := git.current_branch(repo=path)) != self.ticket_row.branch:
            msg = f"{path} is on {on or 'a detached HEAD'}, not on the ticket branch {self.ticket_row.branch}"
            raise TaskPartError(msg)
        if worktree_tracked_dirty_path(self.ticket_row) is not None:
            msg = f"{path} has uncommitted changes: the parts are cut from its head, so commit them first"
            raise TaskPartError(msg)

    def _refuse_taken_names(self) -> None:
        for spec in self.specs:
            branch = part_branch_name(self.ticket_row.branch, spec.name)
            ref = f"refs/heads/{branch}"
            if git.check(repo=str(self.ticket_checkout), args=["show-ref", "--verify", "--quiet", ref]):
                msg = f"branch {branch} already exists"
                raise TaskPartError(msg)
            if (taken := part_checkout_path(self.ticket_checkout, spec.name)).exists():
                msg = f"{taken} already exists"
                raise TaskPartError(msg)

    def _refuse_overlap(self) -> None:
        files = git.run_strict(repo=str(self.ticket_checkout), args=["ls-files"]).splitlines()
        if shared := overlapping_files(files, self.specs):
            listed = "; ".join(f"{file} ({', '.join(names)})" for file, names in sorted(shared.items()))
            msg = f"parts overlap on {listed}: a file belongs to one part"
            raise TaskPartError(msg)

    def create(self, *, note: str = "") -> list[Task]:
        made: list[tuple[Path, str]] = []
        try:
            with transaction.atomic():
                ticket = Ticket.objects.select_for_update().get(pk=self.ticket.pk)
                ticket.refuse_waiting_work(phase=PART_PHASE)
                session = self.ticket.resolve_phase_session(agent_id=PART_SESSION_AGENT)
                tasks = [self._create_part(spec, session, note=note, made=made) for spec in self.specs]
        except Exception:
            self._unmake(made)
            raise
        return tasks

    def _create_part(self, spec: PartSpec, session: Session, *, note: str, made: list[tuple[Path, str]]) -> Task:
        refuse_unapproved_start(self.ticket, phase=PART_PHASE)
        branch = part_branch_name(self.ticket_row.branch, spec.name)
        checkout = part_checkout_path(self.ticket_checkout, spec.name)
        if not git.worktree_add(str(self.ticket_checkout), str(checkout), branch, start_point=self.base_sha):
            msg = f"git could not add the checkout {checkout} on {branch}"
            raise TaskPartError(msg)
        made.append((checkout, branch))
        row = Worktree.objects.create(
            ticket=self.ticket,
            overlay=self.ticket.overlay,
            repo_path=self.ticket_row.repo_path,
            branch=branch,
            extra={"worktree_path": str(checkout)},
        )
        task = Task.objects.create(
            ticket=self.ticket,
            session=session,
            phase=PART_PHASE,
            owns_phase_slot=False,
            subject=f"part {spec.name}",
            execution_reason=self._brief(spec, branch=branch, checkout=checkout, note=note),
        )
        TaskPart.objects.create(
            task=task,
            ticket=self.ticket,
            name=spec.name,
            globs=list(spec.globs),
            branch=branch,
            base_sha=self.base_sha,
            worktree=row,
        )
        return task

    def _brief(self, spec: PartSpec, *, branch: str, checkout: Path, note: str) -> str:
        return (
            f"Part {spec.name} of ticket {self.ticket.pk}. Work only on these paths: {', '.join(spec.globs)}.\n"
            f"Your checkout is {checkout} on branch {branch}, cut from {self.base_sha[:12]}. Commit your work there.\n"
            "Never push this branch: only the ticket branch is pushed. Leave the ticket's own checkout and the paths "
            "of the other parts alone; when every part is done they are merged into the ticket branch.\n"
            f"{note}"
        ).strip()

    def _unmake(self, made: Sequence[tuple[Path, str]]) -> None:
        for checkout, branch in reversed(made):
            try:
                remove_unless_git_keeps_it(str(self.ticket_checkout), str(checkout))
                git.run_strict(repo=str(self.ticket_checkout), args=["branch", "-d", branch])
            except CommandFailedError:
                continue


def _head_of(row: Worktree) -> str:
    return git.run_strict(repo=row.worktree_path, args=["rev-parse", "HEAD"])


def split_ticket(ticket: Ticket, specs: Sequence[PartSpec], *, note: str = "") -> list[Task]:
    return SplitPlan.checked(ticket, specs).create(note=note)
