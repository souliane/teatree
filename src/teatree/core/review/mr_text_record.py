"""What a ticket keeps about its branches' merge request text: the text the run wrote, and the text the factory sent.

The run's text counts while the branch's tree is the one it was written for, so re-authoring a commit or rewriting its
message keeps it, and a renamed branch still finds it by that tree.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, TypedDict

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket
    from teatree.core.review.branch_change import BranchChange

#: ``Ticket.extra`` key: per branch, the text the shipping run wrote and the scope the merge request text was sent for.
WRITTEN_KEY: Final = "mr_text_by_branch"


class MrTextRow(TypedDict, total=False):
    title: str
    body: str
    head: str
    tree: str
    paths: list[str]
    sent: str


def _rows(ticket: "Ticket | None") -> dict[str, MrTextRow]:
    rows = ((ticket.extra or {}) if ticket is not None else {}).get(WRITTEN_KEY)
    return {str(branch): row for branch, row in rows.items() if isinstance(row, dict)} if isinstance(rows, dict) else {}


def _merged(ticket: "Ticket", branch: str, row: MrTextRow) -> None:
    ticket.merge_extra(merge_into_dicts={WRITTEN_KEY: {branch: {**_rows(ticket).get(branch, {}), **row}}})


@dataclass(frozen=True, slots=True)
class WrittenText:
    """The title and body the shipping run wrote, for the branch head *head* and its tree *tree*."""

    title: str
    body: str
    head: str
    tree: str = ""

    @classmethod
    def given(cls, title: str, description: str, *, head: str, tree: str) -> "WrittenText":
        """The run's text, without a first line repeating the title: the title is put back in front of it once."""
        first, _, rest = description.strip().partition("\n")
        body = rest.strip() if title.strip() and first.strip() == title.strip() else description.strip()
        return cls(title.strip(), body, head, tree)

    @classmethod
    def covering(cls, ticket: "Ticket | None", change: "BranchChange") -> "WrittenText | None":
        """The run's text that covers *change*: kept for its branch, else for a branch since renamed to it."""
        rows = _rows(ticket)
        named = rows.get(change.branch)
        candidates = [named] if named is not None else []
        candidates += [row for branch, row in rows.items() if branch != change.branch and row.get("tree")]
        for row in candidates:
            if row.get("head") and (row.get("title") or row.get("body")):
                text = cls(row.get("title", ""), row.get("body", ""), row.get("head", ""), row.get("tree", ""))
                if text.covers(change):
                    return text
        return None

    def covers(self, change: "BranchChange") -> bool:
        return (bool(change.head) and self.head == change.head) or (bool(change.tree) and self.tree == change.tree)

    def record(self, ticket: "Ticket", branch: str) -> None:
        """Keep it for *branch*: every later composition uses it while the branch holds the tree it was written for."""
        _merged(ticket, branch, MrTextRow(title=self.title, body=self.body, head=self.head, tree=self.tree))


@dataclass(frozen=True, slots=True)
class SentText:
    """The paths a merge request's text was last sent for, and that description; empty when none was sent."""

    paths: frozenset[str]
    description: str

    @classmethod
    def of(cls, ticket: "Ticket", branch: str) -> "SentText":
        row = _rows(ticket).get(branch, MrTextRow())
        return cls(frozenset(row.get("paths", [])), row.get("sent", ""))

    def record(self, ticket: "Ticket", branch: str) -> None:
        """Remember it, so a later push knows whether the scope moved and whether someone else changed the text."""
        _merged(ticket, branch, MrTextRow(paths=sorted(self.paths), sent=self.description))
