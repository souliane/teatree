"""Which checkouts exist, so a reaper can tell a dead env dir from a live one.

The single answer to "does a live checkout own this path?", shared by the two
reapers that ask it: :func:`teatree.paths.resolve_data_dir` mints an env dir for ANY
checkout, whether teatree registered it or not.

**The FILESYSTEM is the primary source, not a git registry.** The slug is
``sha256(checkout_path)``, so the question is literally "does this path exist on
disk" — and a registry-derived answer can only ever be a proxy for it. A clone
that is never a candidate produces no gap at all, so its checkouts would read as
dead. Scanning for checkouts directly makes absence mean the path is not on disk.

:class:`CheckoutRegistry` carries the gaps alongside the answer on purpose. An
unreadable directory or an unreadable clone registry leaves an unknown number of
live checkouts unaccounted for, and an unaccounted checkout is indistinguishable
from a dead one — so a caller with a destructive disposition must fail CLOSED on
a non-empty ``gaps`` rather than delete on partial evidence (the standard).

That only holds while ``complete`` means what it says, so **anything the walk
does not cover is a gap**. :func:`excluded_from_walk` and the kernel
views (``/proc``, ``/sys``, cgroup mounts) are the only exclusions, exempt because
they cannot hold a checkout the resolver ever mints an env dir for. Everything else is walked, including
symlinked dirs; the depth cap reports rather than truncates.
"""

import time
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISDIR, S_ISREG

from teatree.config import clone_root
from teatree.core.worktree.clone_paths import known_clone_paths
from teatree.core.worktree.worktree_roots import scanned_worktree_roots
from teatree.utils import git
from teatree.utils.mount_points import read_mount_entries
from teatree.utils.run import CommandFailedError

#: A last-resort bound, NOT a coverage policy. Termination is already guaranteed
#: by the resolved-path dedup below, so this only has to sit clear of any real
#: tree: reaching it records a gap, and a gap keeps EVERY env dir — so a cap that
#: bites does not lose data, it silently costs the whole reclaim. Real depth grows
#: as nested agent worktrees accumulate, and symlink-following inflates it further, which is why
#: the bound is set far above observed depth rather than tuned close to it.
_MAX_SCAN_DEPTH = 64

#: Skipped while scanning. Every entry is a directory that CANNOT be a teatree checkout
#: — a package/venv/tool cache. Nothing is skipped for being merely large or unlikely: a
#: skipped directory that did hold a checkout would be a silent miss with no gap.
_NEVER_A_CHECKOUT = frozenset(
    {".git", "node_modules", "__pycache__", ".venv", ".mypy_cache", ".pytest_cache", ".ruff_cache"}
)

#: Kernel pseudo-filesystems cannot hold a checkout the resolver mints an env dir for.
_KERNEL_VIEW_FSTYPES = frozenset({"proc", "sysfs", "cgroup", "cgroup2", "devpts", "mqueue", "binfmt_misc"})

CACHEDIR_TAG = "CACHEDIR.TAG"
#: What https://bford.info/cachedir/ requires the tag to open with; a file merely so named marks nothing.
CACHEDIR_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"


@dataclass(frozen=True, slots=True)
class CheckoutRegistry:
    """Every checkout path git reports across the known clones, plus what went unread."""

    paths: frozenset[str]
    gaps: tuple[str, ...]
    #: The roots this venue actually walked. A path outside every one of them was
    #: never looked for here, so its absence from :attr:`paths` says nothing about
    #: whether it exists — the distinction that decides (see
    #: :func:`~teatree.core.cleanup.owner_stamps.venue_can_observe`).
    scanned_roots: tuple[Path, ...] = ()
    #: The non-checkout directories the walk listed — where a checkout created later appears.
    listed: tuple[Path, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.gaps


def raw_worktree_paths(repo: str) -> dict[str, str]:
    """Return ``{worktree_path: branch}`` for every LINKED worktree of ``repo``.

    Parses ``git worktree list --porcelain``. The main checkout (the record whose
    path is ``repo`` itself) is excluded — only the linked worktrees are
    candidates. A detached worktree carries no ``branch`` line; it is recorded
    with the literal ``HEAD`` (:data:`git.DETACHED_HEAD`).

    Uses ``run_strict`` so a non-zero git exit RAISES. ``git.run`` passes
    ``expected_codes=None`` and therefore never raises: under it a corrupt clone would
    return an empty parse, indistinguishable from a clone with no worktrees. For the
    env-dir reaper that would remove checkouts from the keep-set and turn a read failure
    into extra deletions.
    """
    raw = git.run_strict(repo=repo, args=["worktree", "list", "--porcelain"])
    main = str(Path(repo).resolve())
    result: dict[str, str] = {}
    current_path = ""
    current_branch = ""
    for line in [*raw.splitlines(), "worktree "]:  # trailing sentinel flushes the last record
        if line.startswith("worktree "):
            if current_path and str(Path(current_path).resolve()) != main:
                result[current_path] = current_branch or git.DETACHED_HEAD
            current_path = line.removeprefix("worktree ")
            current_branch = ""
        elif line.startswith("branch refs/heads/"):
            current_branch = line.removeprefix("branch refs/heads/")
    return result


def candidate_clones(workspace: Path) -> set[str]:
    """The main clones whose worktree registries may hold orphaned worktrees.

    A worktree's registry lives in its source clone, so orphans are found by
    listing each known main clone's worktrees — the same clone set every other
    clone-wide sweep operates over (:func:`known_clone_paths`).
    """
    return {str(clone) for clone in known_clone_paths(workspace)}


def checkout_scan_roots(workspace: Path) -> tuple[Path, ...]:
    """The directory roots a checkout could live under, nested roots collapsed.

    The home directory is included unconditionally: teatree provisions worktrees under
    it, and a root list assembled only from configured paths would let an undiscoverable
    clone's checkouts read as dead. The configured roots are unioned on top so an
    operator who points teatree outside home is still covered.
    """
    return outermost_roots({Path.home(), clone_root(), workspace, *scanned_worktree_roots(workspace)})


def is_tagged_cache(directory: Path) -> bool:
    try:
        with (directory / CACHEDIR_TAG).open("rb") as tag:
            return tag.read(len(CACHEDIR_SIGNATURE)) == CACHEDIR_SIGNATURE
    except OSError:
        return False


def excluded_from_walk(directory: Path) -> bool:
    """Whether a walk skips *directory* without a gap; asked of children only, so a named root is always walked."""
    return directory.name in _NEVER_A_CHECKOUT or is_tagged_cache(directory)


def outermost_roots(candidates: set[Path]) -> tuple[Path, ...]:
    resolved = {path.expanduser() for path in candidates}
    return tuple(
        sorted(root for root in resolved if not any(root != other and root.is_relative_to(other) for other in resolved))
    )


def child_directories(directory: Path) -> tuple[list[Path], list[str]]:
    """The subdirectories of *directory* to walk, and what could not be read.

    A symlinked entry is an ordinary child here: ``is_dir`` follows it, so a
    checkout behind a link is walked like any other. Only what
    :func:`excluded_from_walk` names is dropped without a gap — among it a tagged
    cache, whose uv sdists each carry a ``.git`` no classifier can read.
    """
    try:
        entries = list(directory.iterdir())
    except OSError as exc:
        return [], [f"could not scan {directory} for checkouts ({exc})"]
    children: list[Path] = []
    gaps: list[str] = []
    for entry in entries:
        try:
            if entry.is_dir() and not excluded_from_walk(entry):
                children.append(entry)
        except OSError as exc:
            gaps.append(f"could not stat {entry} ({exc})")
    return children, gaps


def scan_checkout_paths(
    roots: tuple[Path, ...], *, into_checkouts: bool = True, deadline: float | None = None
) -> CheckoutRegistry:
    """Every directory under *roots* carrying checkout metadata, plus what went unread.

    A checkout carries a ``.git`` directory or a classified ``.git`` file. Linked
    worktrees carry ``commondir``; Git distinguishes standalone ``--separate-git-dir``
    checkouts from submodules when that metadata is absent. A submodule is a gap because
    its parent process placement and nested artifact links need one shared guard. The walk
    descends INTO checkouts, because
    teatree's agent worktrees nest inside their own clone
    (``<clone>/.claude/worktrees/…``), and THROUGH symlinked directories, because a
    symlinked dir is an ordinary way to reach a checkout — the host reaches its own
    teatree clone that way.


    **Every path the walk does not cover is a gap.** A skip that records nothing is
    worse than an unreadable one: it drops an unknown number of live checkouts from the
    keep-set while the answer still reads ``complete``, and that completeness is the
    whole evidence a deletion rests on. A skipped symlink and a tree cut at the depth
    cap are therefore both recorded: a checkout can be reachable only through a symlink.

    Recursion is deduplicated on the resolved path, so a symlink loop terminates
    and a tree reachable by several spellings is walked once. The ``.git`` check
    runs BEFORE that dedup and before the listing, so a checkout is recorded
    under every spelling it is reached by, and one whose contents cannot be
    listed is still recorded rather than lost along with them.

    ``into_checkouts=False`` stops at each checkout instead: its source tree is what
    makes a full descent unaffordable, and a linked worktree nested inside it is then
    the clone registry's to report (:mod:`teatree.core.cleanup.venue_population`). A *deadline*
    (``time.monotonic()``) that passes ends the walk as a gap naming what went unscanned.
    """
    found: set[str] = set()
    gaps: list[str] = []
    walked: set[str] = set()
    listed: list[Path] = []
    views = _kernel_views()
    stack = [(root, 0) for root in roots if not _within(root, views)]
    while stack:
        if deadline is not None and time.monotonic() >= deadline:
            gaps.append(f"walk budget exhausted — {len(stack)} director(ies) left unscanned, among them {stack[-1][0]}")
            break
        directory, depth = stack.pop()
        try:
            real = str(directory.resolve(strict=True))
        except OSError as exc:
            gaps.append(f"could not resolve {directory} ({exc})")
            continue
        if _within(Path(real), views):
            continue
        carries_checkout, marker_gap = _carries_checkout(directory)
        if marker_gap:
            gaps.append(marker_gap)
            continue
        if carries_checkout:
            found.add(str(directory))
            found.add(real)
            if not into_checkouts:
                continue
        if real in walked:
            continue
        walked.add(real)
        if depth > _MAX_SCAN_DEPTH:
            gaps.append(f"stopped at depth {_MAX_SCAN_DEPTH} under {directory} — its subtree went unscanned")
            continue
        children, child_gaps = child_directories(directory)
        gaps.extend(child_gaps)
        listed.append(directory)
        stack.extend((child, depth + 1) for child in children if not _within(child, views))
    return CheckoutRegistry(frozenset(found), tuple(gaps), roots, tuple(listed))


def _kernel_views() -> tuple[Path, ...]:
    return tuple(entry.mount_point for entry in read_mount_entries() or () if entry.fstype in _KERNEL_VIEW_FSTYPES)


def _within(path: Path, views: tuple[Path, ...]) -> bool:
    return any(path.is_relative_to(view) for view in views)


def _carries_checkout(directory: Path) -> tuple[bool, str]:
    marker = directory / ".git"
    try:
        try:
            status = marker.stat()
        except FileNotFoundError:
            return False, ""
        marker_mode = status.st_mode
        if S_ISDIR(marker_mode):
            carries_checkout = True
        elif S_ISREG(marker_mode):
            # git itself refuses an empty gitfile, so nothing ever used this directory as a checkout.
            return (False, "") if status.st_size == 0 else _classify_git_file_checkout(directory, marker)
        else:
            return False, f"could not classify {directory}'s .git entry"
    except (OSError, UnicodeDecodeError) as exc:
        # A marker holding non-UTF-8 bytes raises a ValueError, not an OSError, and
        # would escape the scan into worktree_gc and the stamp passes as a traceback.
        return False, f"could not classify {directory}'s .git entry ({exc})"
    return carries_checkout, ""


def _classify_git_file_checkout(directory: Path, marker: Path) -> tuple[bool, str]:
    prefix = "gitdir: "
    value = marker.read_text(encoding="utf-8").strip()
    if not value.startswith(prefix):
        return False, f"could not classify {directory}'s .git file"
    administrative = (directory / value.removeprefix(prefix)).resolve(strict=True)
    commondir = administrative / "commondir"
    try:
        common_value = commondir.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return _classify_separate_git_dir(directory, administrative)
    common = (administrative / common_value).resolve(strict=True)
    if not S_ISDIR(common.stat().st_mode):
        return False, f"could not classify {directory}'s linked-worktree metadata"
    return True, ""


def _classify_separate_git_dir(directory: Path, administrative: Path) -> tuple[bool, str]:
    # The deployed git refuses to run inside a repo whose own config sets core.worktree, as every submodule's does.
    if git.check(repo="/", args=["config", "--file", str(administrative / "config"), "--get", "core.worktree"]):
        return False, f"submodule checkout {directory}: its git dir sets core.worktree"
    try:
        superproject = git.run_strict(repo=str(directory), args=["rev-parse", "--show-superproject-working-tree"])
    except CommandFailedError as exc:
        return False, f"could not classify {directory}'s .git file ({exc})"
    if superproject:
        return False, f"submodule checkout {directory} is nested under {superproject}"
    return True, ""


def live_checkout_paths(workspace: Path, *, deadline: float | None = None) -> CheckoutRegistry:
    """Every checkout path that exists, from the filesystem UNION the git registries.

    The scan is the comprehensive source; the registries are additive, covering a
    checkout git knows about that sits outside every scanned root. Both contribute
    gaps, and a gap from either makes the whole answer incomplete — the sources
    widen coverage, they never vouch for each other. A walk *deadline* cuts short into a gap.
    """
    scan = scan_checkout_paths(checkout_scan_roots(workspace), deadline=deadline)
    found = set(scan.paths)
    gaps = list(scan.gaps)
    for repo in sorted(candidate_clones(workspace)):
        try:
            worktrees = raw_worktree_paths(repo)
        except CommandFailedError as exc:
            gaps.append(f"clone {repo}: could not list worktrees ({exc})")
            continue
        found.add(repo)
        found.update(worktrees)
    return CheckoutRegistry(frozenset(found), tuple(gaps), scan.scanned_roots)


def one_spelling_each(paths: frozenset[str]) -> list[Path]:
    """*paths* with the spellings of one directory collapsed to a single entry.

    The scan records a checkout under every spelling it was reached by, which is
    right for a keep-set (a caller comparing strings must match either) and wrong
    for a work list: a reaper would visit the same directory twice and count it
    twice. An unresolvable path keeps its own spelling rather than dropping out.
    """
    seen: set[str] = set()
    unique: list[Path] = []
    for path in sorted(paths):
        try:
            key = str(Path(path).resolve())
        except OSError:
            key = path
        if key not in seen:
            seen.add(key)
            unique.append(Path(path))
    return unique


__all__ = [
    "CACHEDIR_SIGNATURE",
    "CACHEDIR_TAG",
    "CheckoutRegistry",
    "candidate_clones",
    "checkout_scan_roots",
    "child_directories",
    "excluded_from_walk",
    "is_tagged_cache",
    "live_checkout_paths",
    "one_spelling_each",
    "outermost_roots",
    "raw_worktree_paths",
    "scan_checkout_paths",
]
