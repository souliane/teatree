from pathlib import Path
from typing import TYPE_CHECKING

from teatree.core.modelkit.git_observations import head_at
from teatree.core.models.merge_clear import is_commit_sha
from teatree.core.models.ticket_retest import TESTED_HEAD_KEY
from teatree.core.overlays.runtime import command_argv, command_cwd
from teatree.types import RunCommand
from teatree.utils.git_worktree_query import is_git_checkout

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket
    from teatree.core.models.worktree import Worktree

NO_TEST_COMMAND = "Not tested. No test command configured in the overlay."


def _checkout_head(worktree: "Worktree") -> str:
    path = worktree.worktree_path
    return head_at(path) if path and is_git_checkout(path) else ""


def head_under_test(worktree: "Worktree", command: list[str] | RunCommand) -> str:
    cwd = command_cwd(command)
    path = worktree.worktree_path
    if not command_argv(command) or (cwd is not None and not cwd.resolve().is_relative_to(Path(path).resolve())):
        return ""
    return _checkout_head(worktree)


def record_test_command_head(worktree: "Worktree", head: str = "") -> None:
    if is_commit_sha(head) and head == _checkout_head(worktree):
        worktree.merge_extra(set_keys={"test_command_head": head})
    else:
        worktree.merge_extra(pop_keys=["test_command_head"])


def manual_testing_refusal(ticket: "Ticket") -> str:
    checkouts = list(ticket.worktrees.filter(part__isnull=True))
    if checkouts and all(
        (head := _checkout_head(row)) and row.get_extra().get("test_command_head") == head for row in checkouts
    ):
        return ""
    if ticket.state == ticket.State.CODED:
        ticket.merge_extra(set_keys={"tests_passed": None}, pop_keys=[TESTED_HEAD_KEY])
    return "Not tested. Use `run tests` for each current checkout before visiting testing."
