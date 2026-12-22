"""Whether every failure a testing result records already failed at the merge base of each tested checkout."""

from pathlib import Path

from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.modelkit.testing_findings import carriable_failure
from teatree.core.models.ticket import Ticket
from teatree.quality.gate_receipt import green_receipt_head
from teatree.utils import git
from teatree.utils.run import CommandFailedError


def carried_failures(failing: list[object], *, unnamed: bool, ticket: Ticket, tested_heads: object) -> bool:
    """True iff every failure is a named unit-test command that also fails at the merge base of a covered checkout."""
    if unnamed or not all(carriable_failure(run) and _fails_at_the_merge_base(run) for run in failing):
        return False
    return _every_checkout_green_at_its_tested_head(ticket, tested_heads)


def _fails_at_the_merge_base(run: object) -> bool:
    return isinstance(run, dict) and run.get("merge_base_passed") is False


def _merge_base(ticket: Ticket, path: Path, head: str) -> str:
    """The merge base of *head* with the checkout's target, or '' when git cannot name one."""
    try:
        target = str(get_resolver("target_branch")(ticket, str(path)))
        return git.run_strict(repo=str(path), args=["merge-base", target, head])
    except (CommandFailedError, OSError):
        return ""


def _every_checkout_green_at_its_tested_head(ticket: Ticket, tested_heads: object) -> bool:
    """A missing checkout, an untested one, a receipt at any other head or a comparison off the merge base refuses."""
    tested = _tested_heads_by_path(tested_heads)
    paths = [Path(path) for worktree in ticket.worktrees.all() if (path := worktree.worktree_path)]
    if not paths:
        return False
    for path in paths:
        if not path.is_dir():
            return False
        head, compared_at = tested.get(path.resolve(), ("", ""))
        if not head or green_receipt_head(path) != head:
            return False
        if compared_at in {"", head} or _merge_base(ticket, path, head) != compared_at:
            return False
    return True


def _tested_heads_by_path(tested_heads: object) -> dict[Path, tuple[str, str]]:
    """Each tested checkout's (head, merge base the failures were compared at)."""
    entries = tested_heads if isinstance(tested_heads, list) else []
    return {
        Path(entry["path"]).resolve(): (entry["head"].strip(), str(entry.get("merge_base") or "").strip())
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("path"), str) and isinstance(entry.get("head"), str)
    }
