"""A ticket with a real checkout on its branch, built for splitting into parts."""

from dataclasses import dataclass
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import CommandError

from teatree.core.models import Task, Ticket, Worktree
from teatree.core.models.trivial_plan_skip import mark_trivial_plan_skip
from teatree.core.task_parts.branches import part_branch_name
from tests._git_repo import make_git_repo, run_git
from tests.factories import TicketFactory

TICKET_BRANCH = "factory/42-feat-widgets"
SEED_FILES = {
    "src/api/handler.py": "def handle():\n    return 'api'\n",
    "src/ui/page.py": "def render():\n    return 'ui'\n",
    "docs/guide.md": "# guide\n",
    "shared/config.py": "SETTING = 1\n",
}


@dataclass(frozen=True, slots=True)
class PartedTicket:
    ticket: Ticket
    checkout: Path
    base_sha: str

    def part_checkout(self, name: str) -> Path:
        return self.checkout.parent / f"{self.checkout.name}--part-{name}"

    def part_branch(self, name: str) -> str:
        return part_branch_name(TICKET_BRANCH, name)


def build_ticket(root: Path) -> PartedTicket:
    checkout = root / "ticket-42" / "widgets"
    make_git_repo(checkout, default_branch="main")
    for relative, text in SEED_FILES.items():
        target = checkout / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    run_git(checkout, "add", "-A")
    run_git(checkout, "commit", "-q", "-m", "seed")
    run_git(checkout, "checkout", "-q", "-b", TICKET_BRANCH)
    ticket = TicketFactory(
        state=Ticket.State.PLAN_RECORDED, issue_url="https://gitlab.com/acme/widgets/-/issues/42", overlay="t3-teatree"
    )
    mark_trivial_plan_skip(ticket, reason="the parts are independent edits")
    Worktree.objects.create(
        ticket=ticket,
        overlay="t3-teatree",
        repo_path="widgets",
        branch=TICKET_BRANCH,
        extra={"worktree_path": str(checkout)},
    )
    return PartedTicket(ticket, checkout, run_git(checkout, "rev-parse", "HEAD"))


def split(parted: PartedTicket, *parts: str) -> tuple[str, str]:
    out, err = StringIO(), StringIO()
    argv = [item for part in parts for item in ("--part", part)]
    try:
        call_command("tasks", "split", str(parted.ticket.pk), *argv, stdout=out, stderr=err)
    except (SystemExit, CommandError) as refused:
        return "", f"{err.getvalue()}{refused}"
    return out.getvalue(), err.getvalue()


def part_task(parted: PartedTicket, name: str) -> Task:
    return Task.objects.get(ticket=parted.ticket, part__name=name)
