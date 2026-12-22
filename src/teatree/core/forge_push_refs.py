"""The one ref form ``t3 push`` reads and writes.

A tag sharing a branch's name makes every BARE spelling answer something else:
``rev-parse --abbrev-ref HEAD`` answers ``heads/<name>``, ``rev-parse <name>``
answers the TAG's sha, and ``push <remote> <name>`` refuses the refspec as
ambiguous before any hook runs — so the pre-push gate gets blamed for git's own
refusal. :class:`BranchRef` is where that choice is made once: everything git
reads or writes goes through :attr:`BranchRef.qualified`, and the bare
:attr:`BranchRef.name` survives only in the operator-facing report.
"""

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Self

from teatree.utils.default_branches import PROTECTED_BRANCHES
from teatree.utils.git_run import run_with_status

#: Per-worktree markers of an operation that stopped with HEAD mid-way.
_OPERATION_MARKERS = {
    "rebase-merge": "a rebase",
    "rebase-apply": "a rebase",
    "MERGE_HEAD": "a merge",
    "CHERRY_PICK_HEAD": "a cherry-pick",
    "REVERT_HEAD": "a revert",
    "BISECT_LOG": "a bisect",
}


def _checked_out_branch(repo: str) -> str:
    """The checked-out branch's plain name; ``""`` on a detached HEAD.

    ``rev-parse --abbrev-ref HEAD`` and ``symbolic-ref --short HEAD`` both answer the
    disambiguated ``heads/<name>`` once a tag shares the name, and no later lookup
    resolves that spelling. Plain ``symbolic-ref HEAD`` stays fully qualified, and its
    non-zero exit on a detached HEAD is exactly the ``""`` the caller wants.
    """
    result = run_with_status(repo=repo, args=["symbolic-ref", "HEAD"])
    return result.stdout.strip().removeprefix("refs/heads/") if result.returncode == 0 else ""


@dataclass(frozen=True)
class BranchRef:
    """One branch in the two spellings git needs, so no call site has to pick.

    ``from_head`` publishes HEAD under :attr:`name` rather than the local branch of
    that name; ``unsupported`` keeps a refspec form ``t3 push`` refuses, verbatim.
    """

    name: str
    from_head: bool = False
    unsupported: str = ""
    #: The commit to check and send; once pinned, every check and the push use this commit alone.
    commit: str = ""
    #: The one remote commit the push may overwrite, ``True`` for git's bare lease, ``False`` for a plain push.
    lease: bool | str = False

    @classmethod
    def resolve(cls, *, repo: str, branch: str) -> Self:
        """The branch *branch* denotes, whichever of the accepted spellings it arrived in.

        ``git push`` accepts ``HEAD`` and a fully-qualified ``refs/heads/x`` as well as
        a bare name; normalising here is what keeps all three working rather than being
        refused or, worse, reported unlanded. ``HEAD:<branch>`` is the one refspec form
        accepted; a delete, force or rename refspec is kept as :attr:`unsupported`.
        """
        if not branch or branch == "HEAD":
            return cls(name=_checked_out_branch(repo))
        if ":" not in branch and not branch.startswith("+"):
            return cls(name=branch.removeprefix("refs/heads/"))
        source, _, destination = branch.partition(":")
        name = destination.removeprefix("refs/heads/")
        if source != "HEAD" or not name or name == "HEAD" or name.startswith("refs/") or ":" in name:
            return cls(name="", unsupported=branch)
        return cls(name=name, from_head=True)

    @property
    def qualified(self) -> str:
        return f"refs/heads/{self.name}"

    @property
    def tip_source(self) -> str:
        """The local ref whose tip the push publishes, read live."""
        return "HEAD" if self.from_head else self.qualified

    @property
    def source(self) -> str:
        """What the push delivers: the judged commit once pinned, else the live local ref."""
        return self.commit or self.tip_source

    @property
    def refspec(self) -> str:
        if self.commit:
            return f"{self.commit}:{self.qualified}"
        return f"HEAD:{self.qualified}" if self.from_head else self.qualified

    def pinned(self, commit: str) -> Self:
        return replace(self, commit=commit)

    def lease_flags(self) -> list[str]:
        """A lease sha overwrites the remote branch only while it still holds exactly that commit."""
        if isinstance(self.lease, str):
            return [f"--force-with-lease={self.qualified}:{self.lease}"]
        return ["--force-with-lease"] if self.lease else []

    def moved_refusal(self, repo: str) -> str:
        if not self.commit:
            return f"no judged commit is named for '{self.name}', so nothing is pushed"
        tip = local_tip(repo=repo, ref=self.tip_source)
        if tip == self.commit:
            return ""
        return (
            f"'{self.name}' moved since its commit was judged ({self.commit[:12]} -> {tip[:12] or 'gone'}), so "
            "nothing is pushed: push again to have the new tip judged"
        )


def local_tip(*, repo: str, ref: str) -> str:
    """The sha *ref* points at, or ``""`` when it resolves nothing.

    ``git rev-parse`` ECHOES an unresolvable argument back on stderr and exits 128, so a
    lenient reader hands back the ref NAME as if it were a sha. The return code is the
    only honest signal, so this reads it.
    """
    result = run_with_status(repo=repo, args=["rev-parse", ref])
    return result.stdout.strip() if result.returncode == 0 else ""


def is_checkout(repo: str) -> bool:
    return run_with_status(repo=repo, args=["rev-parse", "--git-dir"]).returncode == 0


def head_is_detached(repo: str) -> bool:
    return not _checked_out_branch(repo)


def operation_in_progress(repo: str) -> str:
    """The operation (``"a rebase"``, ...) holding HEAD mid-way, or ``""`` when none is."""
    args = ["rev-parse"] + [arg for marker in _OPERATION_MARKERS for arg in ("--git-path", marker)]
    result = run_with_status(repo=repo, args=args)
    if result.returncode != 0:
        return "an operation git could not report"
    for operation, path in zip(_OPERATION_MARKERS.values(), result.stdout.splitlines(), strict=True):
        if (Path(repo) / path).exists():
            return operation
    return ""


def stranded_head(repo: str) -> str | None:
    """A commit of HEAD's that no branch, tag or remote-tracking ref holds; ``None`` when unreadable."""
    result = run_with_status(repo=repo, args=["rev-list", "-n1", "HEAD", "--not", "--branches", "--tags", "--remotes"])
    return result.stdout.strip() if result.returncode == 0 else None


def feature_branches_at_head(repo: str) -> list[str]:
    result = run_with_status(
        repo=repo, args=["for-each-ref", "--points-at", "HEAD", "--format=%(refname)", "refs/heads/"]
    )
    names = (line.removeprefix("refs/heads/") for line in result.stdout.splitlines())
    return [name for name in names if name not in PROTECTED_BRANCHES]


__all__ = [
    "BranchRef",
    "feature_branches_at_head",
    "head_is_detached",
    "is_checkout",
    "local_tip",
    "operation_in_progress",
    "stranded_head",
]


def detached_head_detail(repo: str) -> str:
    detail = "refusing to push a detached HEAD — pass --branch HEAD:<branch> to publish HEAD as <branch>"
    on_head = feature_branches_at_head(repo)
    return f"{detail}, or `t3 push --branch {on_head[0]}`" if len(on_head) == 1 else detail


def stranding_detail(repo: str, branch: BranchRef) -> str:
    """Why pushing *branch* from a detached HEAD would leave HEAD's own commits behind; ``""`` if it would not."""
    if branch.from_head or not head_is_detached(repo):
        return ""
    stranded = stranded_head(repo)
    if stranded is None:
        held = "could not be read for a commit no branch holds"
    elif stranded:
        held = f"carries commit {stranded} that no branch holds"
    else:
        return ""
    return (
        f"HEAD (detached) {held}; pushing '{branch.name}' would not deliver it — publish HEAD with "
        f"`t3 push --branch HEAD:{branch.name}`, or keep it with `git branch <name> HEAD`"
    )
