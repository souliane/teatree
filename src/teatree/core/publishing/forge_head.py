"""A merge request's current head as its forge reports it, read through the one reader the loops app installs.

The reaction judge lives in core, the forge clients above it; the reader is registered at app-ready time.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

from teatree.core.review.posted_threads import PostedThread


@dataclass(frozen=True, slots=True)
class HeadVote:
    login: str
    current: bool | None
    bot: bool = False


def independent_votes(
    votes: Iterable[HeadVote], author: str, factory_logins: Iterable[str], *, excluded: Iterable[str] = ()
) -> tuple[HeadVote, ...]:
    """The votes of people other than the author and *excluded*; a factory login votes only on another's work."""
    ours = {name.casefold() for name in factory_logins}
    author = author.casefold()
    barred = {author, *excluded, *(ours if author in ours else ())}
    return tuple(
        vote for vote in votes if vote.login and vote.login not in barred and (vote.login in ours or not vote.bot)
    )


def independent_approvers(votes: Iterable[HeadVote], author: str, factory_logins: Iterable[str]) -> set[str]:
    return {vote.login for vote in independent_votes(votes, author, factory_logins) if vote.current}


@dataclass(frozen=True, slots=True)
class ForgeHead:
    """A merge request's head as the forge reports it, and what was approved and posted by us after its push."""

    head_sha: str
    approved_at_head: bool
    merged: bool = False
    closed: bool = False
    own_approval_at_head: bool = False
    #: Every review thread and note of the merge request; ``None`` when GitLab did not list them all.
    threads: tuple[PostedThread, ...] | None = ()
    votes: tuple[HeadVote, ...] = ()


class ForgeHeadUnreadableError(RuntimeError):
    """The forge did not say what the merge request's head is; the reason is the text."""


class ForgeHeadReader(Protocol):
    def __call__(self, url: str, *, base_url: str = "") -> ForgeHead: ...


_head_readers: dict[bool, ForgeHeadReader | None] = {}


def register_forge_head_reader(reader: ForgeHeadReader | None, *, fresh_reader: ForgeHeadReader | None = None) -> None:
    _head_readers.update({False: reader, True: fresh_reader or reader})


def read_forge_head(url: str, *, fresh: bool = False, base_url: str = "") -> ForgeHead:
    reader = _head_readers.get(fresh)
    if reader is None:
        msg = "no forge reader is installed in this process"
        raise ForgeHeadUnreadableError(msg)
    return reader(url, base_url=base_url) if base_url else reader(url)


__all__ = [
    "ForgeHead",
    "ForgeHeadReader",
    "ForgeHeadUnreadableError",
    "HeadVote",
    "independent_approvers",
    "independent_votes",
    "read_forge_head",
    "register_forge_head_reader",
]
