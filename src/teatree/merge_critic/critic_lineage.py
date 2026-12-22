"""Which earlier merge verdicts of a ticket belong to the merge request being judged, and the ids they demand."""

from dataclasses import dataclass

from teatree.core.models import CriticVerdict, Ticket
from teatree.core.models.critic_verdict import CriticItemVerdict
from teatree.core.models.ticket_worktree_checks import dispatch_worktree_path
from teatree.core.worktree.target_branch import resolve_target_branch
from teatree.merge_gates.merge_gates import MERGE_TRANSITION
from teatree.utils import git
from teatree.utils.run import CommandFailedError


def demanded_findings(verdict: CriticVerdict) -> list[tuple[CriticItemVerdict, tuple[str, ...]]]:
    """Each item of *verdict* with the ids a later verdict must cite; a failed item without points owes its own."""
    return [
        (
            item,
            tuple(point.id for point in item.points)
            or ((f"{verdict.head_sha}:{item.slug}:0",) if item.is_fail() else ()),
        )
        for item in verdict.item_verdicts()
    ]


@dataclass(frozen=True, slots=True)
class MergeLineage:
    """The merge verdicts on the branch of one head: those in ``<target>..<head>``, or all when git cannot say."""

    head: str
    rounds: tuple[CriticVerdict, ...]
    unreadable: str = ""

    @classmethod
    def read(cls, ticket: Ticket, head: str) -> "MergeLineage":
        head = head.strip().lower()
        verdicts = tuple(
            CriticVerdict.objects.filter(ticket=ticket, transition=MERGE_TRANSITION).order_by("recorded_at", "pk")
        )
        if all(verdict.head_sha == head for verdict in verdicts):
            return cls(head, verdicts)
        worktree = dispatch_worktree_path(ticket)
        if not worktree:
            return cls(head, verdicts, unreadable="no ticket worktree on disk")
        try:
            listed = git.run_strict(
                repo=worktree, args=["rev-list", f"{resolve_target_branch(ticket, worktree)}..{head}"]
            )
        except (OSError, CommandFailedError) as failed:
            reason = next(iter(str(failed).splitlines()), "") or type(failed).__name__
            return cls(head, verdicts, unreadable=f"git could not list the branch: {reason}")
        heads = frozenset(listed.split())
        return cls(head, tuple(verdict for verdict in verdicts if verdict.head_sha in heads))

    def previous(self) -> CriticVerdict | None:
        return next((verdict for verdict in reversed(self.rounds) if verdict.head_sha != self.head), None)

    def resolution_demand(self) -> str:
        """The brief lines saying how the lineage was read and every id the check demands; ``""`` for neither."""
        previous = self.previous()
        ids = [
            f"- {item.slug}: {finding}"
            for item, findings in (demanded_findings(previous) if previous is not None else [])
            for finding in findings
        ]
        note = (
            f"LINEAGE UNREADABLE ({self.unreadable}): the newest verdict at any other head counts as previous.\n"
            if self.unreadable
            else ""
        )
        demand = (
            "FINDING IDS TO RESOLVE: copy each into that item's resolutions array as finding_id, exactly as "
            "written (an id ending :0 is the failed item itself):\n" + "\n".join(ids) + "\n"
            if ids
            else ""
        )
        return note + demand
