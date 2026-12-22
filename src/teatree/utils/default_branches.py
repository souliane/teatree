"""The default branch names, spelled here alone, and the one rule on pushing to a default branch.

No push from here writes a default branch, plain, forced, leased or deleting: its changes land through a merge
request. A default branch is one of :data:`PROTECTED_BRANCHES`, or the branch the remote itself lists as its default.
Stdlib-only, so the writer rules, the command screens and the git helpers import it cheaply.
"""

from typing import Final

#: The names a repository's default branch most often has, in the order a probe for it tries them.
PROBED_DEFAULT_BRANCHES: Final = ("main", "master", "development")
PROTECTED_BRANCHES: Final = frozenset({*PROBED_DEFAULT_BRANCHES, "develop", "trunk", "release"})
#: Branches no ticket works on: a default, or no branch at all.
NON_FEATURE_BRANCHES: Final = PROTECTED_BRANCHES | {"HEAD"}
HEADS: Final = "refs/heads/"


def is_default_branch(branch: str, *, remote_default: str = "") -> bool:
    name, default = branch.removeprefix(HEADS), remote_default.removeprefix(HEADS)
    return name in PROTECTED_BRANCHES or (bool(default) and name == default)


def default_branch_refusal(branch: str, *, remote_default: str | None) -> str:
    """Why a push to *branch* is refused, ``""`` when it is not; a *remote_default* of ``None`` could not be read."""
    name = branch.removeprefix(HEADS)
    if is_default_branch(name, remote_default=remote_default or ""):
        return f"'{name}' is a default branch, which no push writes: its changes land through a merge request"
    if remote_default is None:
        return (
            f"the default branch could not be read, so a push to '{name}' cannot be shown to stay off it (fail closed)"
        )
    return ""
