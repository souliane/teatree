"""Classify an on-disk checkout from the filesystem alone.

A linked worktree reaches its repository through the ABSOLUTE ``gitdir:`` pointer in
its ``.git`` file, so when that pointer names a path this venue cannot see — a host
``git worktree add`` tree bind-mounted into the container, whose clone lives only on
the host — every ``git`` query about the checkout fails exactly as it would for a
directory that was never a checkout. The two need opposite fixes (mount the clone vs.
stand somewhere else), so a refusal that cannot name which one it hit dead-ends.

Pure ``pathlib``, no ``git`` subprocess: the classification has to work precisely
where ``git`` cannot answer.
"""

from enum import Enum
from pathlib import Path

from teatree.git_sha import is_full_git_sha
from teatree.utils.default_branches import NON_FEATURE_BRANCHES

_GITDIR_PREFIX = "gitdir:"


class CheckoutKind(Enum):
    """What an on-disk path is, as far as adoption is concerned."""

    NOT_A_CHECKOUT = "not_a_checkout"
    MAIN_CLONE = "main_clone"
    LINKED_WORKTREE = "linked_worktree"
    UNREACHABLE_GITDIR = "unreachable_gitdir"


def gitdir_pointer(checkout: str | Path) -> Path | None:
    """The gitdir a linked worktree's ``.git`` file points at, or ``None``.

    ``None`` covers every non-linked-worktree shape (a clone's ``.git`` directory, a
    plain directory, a missing path) and a ``.git`` file that does not carry the
    pointer. Git normally writes an absolute path but supports a relative one
    (``--relative-paths``), which is resolved against the checkout.
    """
    marker = Path(checkout) / ".git"
    if not marker.is_file():
        return None
    try:
        first = marker.read_text(encoding="utf-8").strip().splitlines()[0]
    except (OSError, UnicodeDecodeError, IndexError):
        return None
    if not first.startswith(_GITDIR_PREFIX):
        return None
    return _resolve_recorded(first[len(_GITDIR_PREFIX) :].strip(), Path(checkout))


def checkout_of_admin_entry(entry: Path) -> Path | None:
    """The checkout a clone's ``worktrees/<id>`` admin *entry* points back at, or ``None`` when unreadable.

    Its ``gitdir`` file names the checkout's ``.git``; under ``--relative-paths`` that name is
    relative to *entry*, so the raw text is not comparable to a checkout path.
    """
    try:
        recorded = (entry / "gitdir").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return _resolve_recorded(recorded, entry).parent if recorded else None


def _resolve_recorded(recorded: str, base: Path) -> Path:
    pointer = Path(recorded)
    return pointer if pointer.is_absolute() else (base / pointer).resolve()


def classify_checkout(checkout: str | Path) -> CheckoutKind:
    """Which :class:`CheckoutKind` *checkout* is, using only the filesystem."""
    path = Path(checkout)
    if (path / ".git").is_dir():
        return CheckoutKind.MAIN_CLONE
    pointer = gitdir_pointer(path)
    if pointer is None:
        return CheckoutKind.NOT_A_CHECKOUT
    return CheckoutKind.LINKED_WORKTREE if pointer.is_dir() else CheckoutKind.UNREACHABLE_GITDIR


def runs_this_process(checkout: Path) -> bool:
    return Path(__file__).resolve().is_relative_to(checkout.resolve())


def never_a_ticket_checkout(path: Path, branch: str) -> str:
    """Why a row on *path* and *branch* was never a ticket's checkout, or ``""``.

    A clone on its default branch, or the clone this process runs from, is what adoption refuses; a clone on a
    feature branch can be a checkout a run was given, so it is not named here.
    """
    if classify_checkout(path) is not CheckoutKind.MAIN_CLONE:
        return ""
    if runs_this_process(path):
        return f"{path} is the tree the factory runs from"
    return f"{path} is a main clone on its default branch {branch}" if branch in NON_FEATURE_BRANCHES else ""


def _file_generation(path: Path) -> tuple[int, int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_ctime_ns


class TrackedFiles:
    """Compare tracked files against a pre-lock read without invoking Git under the lock."""

    def __init__(self, paths: tuple[Path, ...]) -> None:
        self._states = {path: _file_generation(path) for path in paths}
        self._nested = {
            p.parent: checkout_generation(p.parent, None, registered=True) for p in paths if p.name == ".git"
        }

    def unchanged(self) -> bool:
        try:
            return all(_file_generation(path) == state for path, state in self._states.items()) and all(
                recorded and checkout_generation(path, None, registered=True) == recorded
                for path, recorded in self._nested.items()
            )
        except OSError:
            return False


def checkout_generation(path: Path, branch: str | None, *, registered: bool = False) -> tuple[object, ...]:
    """Detect checkout, branch, remote or staging changes without running Git in a write window."""
    try:
        if gitdir := gitdir_pointer(path):
            marker = gitdir / "commondir"
            common = (gitdir / marker.read_text(encoding="utf-8").strip()).resolve() if marker.is_file() else gitdir
        elif registered and (path / ".git").is_dir():
            common = gitdir = (path / ".git").resolve()
        else:
            return ()
        head = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
        if (
            branch is not None
            and head != f"ref: refs/heads/{branch}"
            and not (branch == "HEAD" and is_full_git_sha(head))
        ):
            return ()
        return (
            gitdir,
            head,
            _file_generation(gitdir / "HEAD"),
            _file_generation(common / "config"),
            _file_generation(gitdir / "config.worktree"),
            _file_generation(common / head.removeprefix("ref: ")) if head.startswith("ref: refs/heads/") else None,
            _file_generation(gitdir / "index"),
        )
    except (OSError, UnicodeError):
        return ()
