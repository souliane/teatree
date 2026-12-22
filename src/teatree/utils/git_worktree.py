"""Worktree management and the teardown data-loss guards.

The worktree partition of :mod:`teatree.utils.git`. Holds worktree add/remove
and the "absent from all remotes" guard, all via the
:mod:`teatree.utils.git_run` runners.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from teatree.utils.git_remote_ops import remote_url
from teatree.utils.git_run import check, run, run_strict
from teatree.utils.git_sync import fetch_branch, remote_heads
from teatree.utils.git_upstream import normalize_branch_upstream
from teatree.utils.git_worktree_query import OWN_LOCK_REASON, WorktreeRecord, list_worktrees
from teatree.utils.run import CommandFailedError, run_checked

logger = logging.getLogger(__name__)

# A git reflog line is "<old-sha> <new-sha> <committer> <ts> <tz>\t<message>";
# fewer than two whitespace fields means there is no <new-sha> to recover.
_REFLOG_MIN_FIELDS = 2
_MOVE_POSITIONALS = 2

# teatree locks the checkouts it registers. A ``git worktree prune`` deregisters every checkout whose folder is absent
# where it runs, and an agent run's pod holds its own ticket's folder alone while it shares the clone. The reason tells
# this lock from one somebody set by hand, which teatree never lifts.
#: What ``git worktree add`` takes to register a checkout locked from its first moment.
LOCKED_FROM_THE_START = ("--lock", "--reason", OWN_LOCK_REASON)


def keep_registered(repo: str, path: str) -> None:
    """Lock the registration of *path*; one that is locked already keeps the lock and the reason it has."""
    check(repo=repo, args=["worktree", "lock", "--reason", OWN_LOCK_REASON, path])


def keep_all_registered(repo: str) -> None:
    """Lock every checkout of *repo* that is here and has no lock yet, whoever registered it.

    A clone git cannot list is left as it is and logged: it stops no run that has nothing to do with it.
    """
    try:
        records = list_worktrees(repo)
    except (CommandFailedError, OSError) as exc:
        logger.warning("the checkouts of %s were not locked: %s", repo, exc)
        return
    for record in records:
        if not (record.locked or record.kept) and (record.path / ".git").is_file():
            keep_registered(repo, str(record.path))


def let_go(repo: str, path: str) -> None:
    """Lift the lock on *path*, for a caller that has read that it is teatree's own."""
    check(repo=repo, args=["worktree", "unlock", path])


def _registered(repo: str, path: str) -> WorktreeRecord | None:
    try:
        records = list_worktrees(repo)
    except CommandFailedError:
        return None
    return next((record for record in records if record.path.resolve() == Path(path).resolve()), None)


def removal_failure(repo: str, path: str) -> str:
    """What a removal git refused is reported as: a lock somebody set on *path* is named."""
    record = _registered(repo, path)
    if record is None or not record.locked:
        return f"git worktree remove failed for {path}"
    return f"git worktree remove failed for {path}: somebody locked it ({record.lock_reason or 'no reason given'})"


def remove_unless_git_keeps_it(repo: str, path: str) -> None:
    """Remove the checkout at *path* unless it holds files git keeps; ``CommandFailedError`` says it was kept."""
    with own_lock_lifted(repo, path):
        run_strict(repo=repo, args=["worktree", "remove", path])


@contextmanager
def own_lock_lifted(repo: str, path: str) -> Iterator[None]:
    """Lift teatree's own lock on *path* for the block; the checkout is locked again if it is still registered there."""
    record = _registered(repo, path)
    if record is None or not record.kept:
        yield
        return
    let_go(repo, path)
    try:
        yield
    finally:
        keep_registered(repo, path)


def worktree_destination(args: list[str], *, add: bool) -> str | None:
    index = worktree_destination_index(args, add=add)
    return None if index is None else args[index]


def worktree_destination_index(args: list[str], *, add: bool) -> int | None:
    positions: list[int] = []
    i = 0
    options = True
    while i < len(args):
        word = args[i]
        bundled_branch = (
            word.startswith("-")
            and not word.startswith(("-b", "-B"))
            and word[-1:] in {"b", "B"}
            and set(word[1:]) <= set("qfdbB")
        )
        if word == "--":
            options = False
        elif options and add and (word in {"-b", "-B", "--reason"} or bundled_branch):
            i += 1
        elif options and word.startswith("-"):
            pass
        else:
            positions.append(i)
        i += 1
    if add:
        return positions[0] if positions else None
    return positions[-1] if len(positions) >= _MOVE_POSITIONALS else None


def recovered_head_sha_after_ref_gone(wt_path: str) -> str | None:
    """Return the worktree's last HEAD SHA when its checked-out branch ref is gone.

    A forge post-merge branch deletion leaves a worktree's HEAD a *dangling
    symref*: ``refs/heads/<branch>`` is gone, so ``git rev-parse HEAD`` and every
    ``HEAD@{N}`` reflog walk in the worktree dir exit 128 ("unknown revision").
    The tip SHA survives only in the per-worktree HEAD reflog (``logs/HEAD`` under
    the worktree's gitdir), which git itself keeps but cannot resolve through the
    dangling symref. This reads that reflog's most-recent entry — the
    authoritative record of what HEAD pointed at before the ref vanished — and
    returns the resolved commit SHA.

    Used only on the rc=128 branch of the teardown data-loss probe: a recovered
    SHA lets the caller decide by *containment in a remote* instead of refusing
    blindly. Returns ``None`` when there is nothing safe to recover — the dir is
    gone, no reflog exists, the entry is malformed, or the SHA does not resolve to
    a commit in ``wt_path`` — so the caller keeps its fail-closed refusal.
    """
    if not Path(wt_path).is_dir():
        return None
    git_dir = run(repo=wt_path, args=["rev-parse", "--absolute-git-dir"])
    if not git_dir:
        return None
    head_log = Path(git_dir) / "logs" / "HEAD"
    if not head_log.is_file():
        return None
    try:
        last_entry = head_log.read_text(encoding="utf-8").splitlines()[-1]
    except (OSError, IndexError):
        return None
    # The second whitespace field is the SHA HEAD moved TO (the surviving tip).
    fields = last_entry.split()
    if len(fields) < _REFLOG_MIN_FIELDS:
        return None
    candidate = fields[1]
    resolved = run(repo=wt_path, args=["rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"])
    return resolved or None


def commits_absent_from_all_remotes(repo: str, ref: str) -> list[str]:
    """Return ``ref`` commits not reachable from ANY ``refs/remotes/*`` ref.

    The data-loss guard for worktree teardown. ``ref`` is any revision
    git accepts — a branch name, or the literal ``HEAD`` when probing a worktree
    directory directly (robust to a DB-vs-git branch drift and to detached HEAD).
    Unlike :func:`unsynced_commits` (which compares against ``origin/main`` only
    and therefore flags pushed-but-unmerged branches), ``--not --remotes`` is
    empty whenever the tip's own SHA was pushed anywhere — to its own remote
    tracking ref or to main as a fast-forward / merge commit. It is NOT empty for
    a squash-merge: that rewrites the branch's commits into a NEW SHA on the
    default branch, so the original commit is absent-from-all-remotes by SHA even
    though its WORK is shipped — a patch-id comparison
    (:func:`teatree.core.management.commands._workspace.cleanup.is_squash_merged`)
    is what recognises that case. A non-empty result here means these commits
    exist on NO remote BY SHA: removing the worktree on this signal alone would
    destroy a genuinely-unmerged tip. Returns ``"<sha> <subject>"`` lines (newest
    first).

    **Fails closed.** Uses :func:`run_strict` so a non-zero ``git log`` exit
    (invalid/missing ref, corrupt repo, any git error) raises
    ``CommandFailedError`` rather than yielding an empty list. For a data-loss
    guard, "we couldn't determine whether the commits are pushed" must block
    teardown, not allow it. The legitimate empty case (``git log`` exits 0 with
    no output because the ref genuinely has nothing absent from remotes)
    still returns ``[]`` and allows teardown.

    **Only as fresh as local ``refs/remotes/*``.** This is a purely local graph
    query — it never contacts a remote. A tracking ref goes STALE when its branch
    is deleted upstream by anything other than this clone (a forge's
    auto-delete-on-merge, or a sibling clone), and against a stale ref this
    returns ``[]`` for commits that exist on NO remote — the exact misread that
    authorises reaping the last copy of unmerged work. A destructive caller MUST
    therefore pass :func:`teatree.utils.git.fetch_all_prune` first and fail
    closed when it returns ``False``. Read-only callers may accept the staleness.
    """
    output = run_strict(repo=repo, args=["log", ref, "--not", "--remotes", "--oneline"])
    return [line for line in output.splitlines() if line.strip()]


def worktree_remove(repo: str = ".", path: str = "") -> bool:
    """Remove the checkout at *path*, teatree's own lock on it lifted; a lock somebody else set refuses the removal."""
    with own_lock_lifted(repo, path):
        return check(repo=repo, args=["worktree", "remove", "--force", path])


def worktree_move(repo: str, src: str, dst: str) -> None:
    """``git worktree move <src> <dst>`` run from *repo* (the source clone).

    Updates git's worktree admin (the per-worktree gitdir + the gitfile pointer)
    so the moved worktree stays linked to its clone — the reason a raw ``mv`` is
    wrong (it leaves git's metadata pointing at the stale path). Run from *repo*
    (the clone, or any OTHER worktree), never from inside *src*: git refuses to
    move the worktree it is currently sitting in. Raises ``CommandFailedError``
    on failure so the caller can report-and-continue. teatree's own lock moves along; one
    somebody else set refuses the move.
    """
    with own_lock_lifted(repo, src):
        run_strict(repo=repo, args=["worktree", "move", src, dst])
    keep_registered(repo, dst)


def locked_worktree_paths(repo: str) -> set[str]:
    """Resolved paths of *repo*'s worktrees somebody locked; teatree's own lock is none of them.

    A locked worktree must never be relocated. A thin derivation of
    :func:`list_worktrees`; paths are ``resolve()``-d so they compare equal to a
    caller's ``Path(...).resolve()``.
    """
    return {str(record.path.resolve()) for record in list_worktrees(repo) if record.locked}


def worktree_add_at_ref(repo: str, path: str, ref: str) -> bool:
    """Materialise a detached worktree at an explicit ``ref`` (SHA or branch).

    The e2e ladder provisions each repo at a resolved ref — a recorded
    last-green SHA or ``origin/main`` — not only at a branch HEAD. ``git
    worktree add <path> <ref>`` checks out ``ref`` in a detached HEAD, which
    is exactly what running the e2e against a recorded SHA-set requires.
    """
    return check(repo=repo, args=["worktree", "add", *LOCKED_FROM_THE_START, "--detach", path, ref])


class NoStartPointError(Exception):
    """The clone lacks the remote, or the remote holds neither ref: a retry reads the same answer."""


def cut_start_point(repo: str, branch: str, *, base: str) -> str:
    """The live-fetched ref a new *branch* is cut from — its origin tip, else *base* — never a local ref or HEAD."""
    base_remote, _, base_name = base.partition("/")
    wanted = {"origin": [branch]}
    wanted.setdefault(base_remote, []).append(base_name)
    if missing := [remote for remote in wanted if not remote_url(repo, remote)]:
        msg = f"{repo} has no {' or '.join(missing)} remote to cut {branch} from"
        raise NoStartPointError(msg)
    held = {f"{remote}/{name}" for remote, names in wanted.items() for name in remote_heads(repo, names, remote=remote)}
    start = next((ref for ref in (f"origin/{branch}", base) if ref in held), "")
    if not start:
        msg = f"{base_remote} has no {base_name} to cut {branch} from"
        raise NoStartPointError(msg)
    remote, _, name = start.partition("/")
    fetch_branch(repo, name, remote=remote)
    return start


def worktree_add(repo: str, path: str, branch: str, *, create_branch: bool = True, start_point: str = "") -> bool:
    """``git worktree add`` for *branch* — a created branch is born at an explicit *start_point*.

     ``-b <branch>`` with no start point forks the clone's current HEAD, whatever
     the main clone happens to have checked out, so a created branch without one
     is refused outright rather than defaulted; :func:`cut_start_point` is where a
     caller gets one.

     Whatever tracking git derives from that start point is then normalised:
    a branch cut from ``origin/main`` would otherwise track ``main``,
     and ``git push`` on it aims at ``main`` under ``push.default = upstream``.
     Only the created branch is normalised — an existing branch's upstream is the
     repair command's business, not a side effect of checking it out.
    """
    if create_branch and not start_point:
        msg = f"refusing to create {branch} without a start point: it would fork whatever HEAD {repo} has"
        raise ValueError(msg)
    what = ["-b", branch, path, start_point] if create_branch else [path, branch]
    args = ["worktree", "add", *LOCKED_FROM_THE_START, *what]
    try:
        run_checked(["git", "-C", repo, *args])
    except CommandFailedError:
        return False
    if create_branch:
        normalize_branch_upstream(repo, branch)
    return True
