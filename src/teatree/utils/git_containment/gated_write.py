"""The one commit and the one merge the control plane makes in a checkout, gated by the repository's own hooks.

Where runs write the checkouts (``in_control_plane``), the control plane's git runs no hook of the checkout. So the
repository's commit or merge hooks run in a slot first, on the tree about to be recorded, and git then records exactly
that tree, saying with ``Hooks.RAN_ELSEWHERE`` that its hooks ran. Everywhere else git runs as it always did.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import ClassVar, Final

from teatree.deploy_roles import in_control_plane
from teatree.utils.git_containment.argv import NO_REPLACE, Hooks
from teatree.utils.git_run import run_with_status
from teatree.utils.run import CommandFailedError, CompletedProcess

#: A slot's judgement of a commit's or a merge's gate hooks on a checkout: ``""`` when they passed, else why not.
type Judge = Callable[[str, str, str], str]
NO_JUDGE: Final = "nothing in this process runs the repository's {verb} hooks in a slot, so the {verb} is not made"
UNWRITABLE: Final = "the index of the {verb} cannot be written as a tree, so its hooks have nothing to judge"
MOVED: Final = (
    "the index of the {verb} changed while its hooks ran in a slot, so it is not made on a tree they never saw"
)
UNBOUND: Final = "the {verb} recorded another tree or other parents than its hooks judged; HEAD is back on {head}"


class SlotJudge:
    """The slot verdict the overlay's sandbox registers at app-ready, so this leaf imports none."""

    judge: ClassVar[Judge | None] = None

    @classmethod
    def of(cls, repo: str, verb: str, message: str = "") -> str:
        return NO_JUDGE.format(verb=verb) if cls.judge is None else cls.judge(repo, verb, message)


def _read(repo: str, *args: str) -> str:
    done = run_with_status(repo=repo, args=[NO_REPLACE, *args])
    return done.stdout.strip() if done.returncode == 0 else ""


def _refused(argv: Sequence[str], detail: str) -> CompletedProcess[str]:
    return CompletedProcess(list(argv), 1, "", detail)


@dataclass(frozen=True, slots=True)
class _Judged:
    """The tree a slot's hooks judged and the parents it goes on: the one commit the worker may then record."""

    verb: str
    tree: str
    parents: tuple[str, ...]

    def recorded(self, repo: str, done: CompletedProcess[str]) -> CompletedProcess[str]:
        """*done* when HEAD is exactly the judged commit, else HEAD put back and the record refused."""
        made = _read(repo, "log", "-1", "--format=%H %T %P", "HEAD").split()
        if made[1:] == [self.tree, *self.parents]:
            return done
        head = self.parents[0] if self.parents else ""
        put_back = ["update-ref", "HEAD", head] if head else ["update-ref", "-d", "HEAD"]
        run_with_status(repo=repo, args=[*put_back, *made[:1]])
        return _refused(done.args, UNBOUND.format(verb=self.verb, head=head[:12] or "no commit"))


def _judged(repo: str, verb: str, message: str, parents: tuple[str, ...]) -> _Judged | str:
    """The judged commit, or why there is none: an unwritable index, the hooks' refusal, or an index that moved."""
    if not (tree := _read(repo, "write-tree")):
        return UNWRITABLE.format(verb=verb)
    if detail := SlotJudge.of(repo, verb, message):
        return detail
    return _Judged(verb, tree, parents) if _read(repo, "write-tree") == tree else MOVED.format(verb=verb)


def _gated_commit(repo: str, argv: list[str], message: str, timeout: float | None) -> CompletedProcess[str]:
    head = _read(repo, "rev-parse", "--verify", "-q", "HEAD")
    judged = _judged(repo, "commit", message, (head,) if head else ())
    if isinstance(judged, str):
        return _refused(argv, judged)
    done = run_with_status(repo=repo, args=Hooks.RAN_ELSEWHERE.on(argv), timeout=timeout)
    return done if done.returncode else judged.recorded(repo, done)


def commit(repo: str = ".", message: str = "", *, timeout: float | None = None) -> None:
    """Commit what *repo* has staged with *message*; raises :class:`CommandFailedError` when nothing is committed."""
    argv = ["commit", "--quiet", "--message", message]
    if in_control_plane():
        done = _gated_commit(repo, argv, message, timeout)
    else:
        done = run_with_status(repo=repo, args=argv, timeout=timeout)
    if done.returncode:
        raise CommandFailedError(["git", "-C", repo, *argv], done.returncode, done.stdout, done.stderr)


def abort_merge(repo: str) -> None:
    """Take a merge that did not finish back out; one that never started leaves nothing to undo."""
    run_with_status(repo=repo, args=["merge", "--abort"])


def merge(repo: str, args: Sequence[str], *, timeout: float | None = None) -> CompletedProcess[str]:
    """``git merge <args>`` in *repo*, its last argument the commit merged; a conflict is left for the caller.

    Gated, a merge that can fast-forward does (it records no commit); any other stops before its commit, its hooks run
    in a slot on the merged index, and the merge is concluded on that tree only, or aborted.
    """
    argv = ["merge", *args]
    if not in_control_plane():
        return run_with_status(repo=repo, args=argv, timeout=timeout)
    if "--no-ff" not in args:
        fast_forward = run_with_status(repo=repo, args=Hooks.FAST_FORWARD_ONLY.on(argv), timeout=timeout)
        if fast_forward.returncode == 0:
            return fast_forward
    head = _read(repo, "rev-parse", "--verify", "-q", "HEAD")
    other = _read(repo, "rev-parse", "--verify", "-q", f"{args[-1]}^{{commit}}")
    started = run_with_status(repo=repo, args=Hooks.NO_COMMIT.on(argv), timeout=timeout)
    if started.returncode or not _read(repo, "rev-parse", "--verify", "-q", "MERGE_HEAD"):
        return started
    judged = _judged(repo, "merge", "", (head, other))
    if isinstance(judged, str):
        abort_merge(repo)
        return _refused(argv, judged)
    done = run_with_status(repo=repo, args=Hooks.RAN_ELSEWHERE.on(["commit", "--quiet", "--no-edit"]), timeout=timeout)
    if done.returncode:
        abort_merge(repo)
        return done
    return judged.recorded(repo, done)
