"""The ``Worktree.extra`` keys that say where a row's checkout lives."""

from typing import TypedDict


class WorktreeLocationExtra(TypedDict, total=False):
    worktree_path: str
    #: Where a provision places the checkout, recorded when it creates the row and before the checkout exists.
    slot: str
    clone_path: str
