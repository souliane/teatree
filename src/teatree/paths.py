"""XDG-compliant data paths — leaf module with no teatree dependencies.

Worktree code is auto-isolated onto a per-worktree data dir under the sibling
``teatree-worktrees`` root, never nested under the canonical data dir, so
doctor and settings never mistake it for stale state. An explicit attempt to
point worktree code at the true canonical data dir is a hard error.
"""

import functools
import hashlib
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from teatree.generation import CLONE_DIR_ENV, GENERATION_ENV
from teatree.git_sha import is_full_git_sha
from teatree.mount_identity import physical_location

_TRUE_CANONICAL_DATA_DIR = Path.home() / ".local" / "share" / "teatree"

#: Beside the control state: when each GitLab events subscription was first pulled here. Every settings module reads it.
GITLAB_EVENTS_WATERMARK_DIRNAME = "gitlab-events-not-before"

#: Env name carrying the DIRECTORY of the control state volume: the webhook spool and the events watermark.
CONTROL_DB_DIR_ENV = "T3_CONTROL_DB_DIR"

#: Where the control state volume is mounted when the env names nothing.
DEFAULT_CONTROL_DB_DIR = Path("/var/lib/teatree/control-db")


class SourceTree:
    """The factory's own source tree: the image sets the setting, and a clone working on teatree may name itself."""

    SETTING = "FACTORY_SRC_DIR"

    @classmethod
    def configured(cls, env: Mapping[str, str] | None = None) -> Path | None:
        """The tree the setting names, ``~`` expanded; ``None`` when it is unset or blank."""
        named = (os.environ if env is None else env).get(cls.SETTING, "").strip()
        return Path(named).expanduser() if named else None


def control_db_dir(env: Mapping[str, str]) -> Path:
    """The directory holding the control state volume: spool, watermark and the legacy SQLite file."""
    override = env.get(CONTROL_DB_DIR_ENV, "").strip()
    return Path(override) if override else DEFAULT_CONTROL_DB_DIR


def control_state_dir_in(data_dir: Path, *, env: Mapping[str, str], home: Path | None = None) -> Path:
    """The control state directory for *data_dir* — the volume for the REAL install only.

    A data dir that IS the machine's canonical one resolves into the control state volume.
    Every other data dir — a per-worktree isolated dir, an explicit ``XDG_DATA_HOME``
    sandbox, a test's ``tmp_path`` home — keeps its state beside itself.
    """
    canonical_data_dir = _TRUE_CANONICAL_DATA_DIR if home is None else home / ".local" / "share" / "teatree"
    return control_db_dir(env) if data_dir == canonical_data_dir else data_dir


# A repo root that is definitionally NOT a worktree (no ``.git`` file), so
# ``primary_data_dir`` takes its primary branch.
PRIMARY_CLONE_SENTINEL = Path("/nonexistent-primary-clone")


class ResolvedDataDir(NamedTuple):
    """The resolved data dir plus whether it was auto-isolated for a worktree.

    ``auto_isolated`` is ``True`` only for the worktree-without-explicit-XDG case.
    """

    path: Path
    auto_isolated: bool

    @staticmethod
    def reset_cache() -> None:
        """Clear the per-process data-dir memo — a test re-resolves on the next access."""
        _resolved_data_dir.cache_clear()


class CanonicalDBFromWorktreeError(RuntimeError):
    """Raised when worktree code is pointed at the real canonical data dir."""

    def __init__(self, repo_root: Path) -> None:
        message = (
            f"Refusing to use the canonical data dir from a worktree checkout "
            f"({repo_root}). Unset XDG_DATA_HOME so it auto-isolates, or run via "
            f"`t3` (which isolates automatically). If a `t3` command is broken, "
            f"fix it and retry — do not work around it with manual commands."
        )
        super().__init__(message)


class UnverifiedCanonicalDbAccessError(RuntimeError):
    """An unregistered source root cannot resolve the canonical data dir.

    Only the exact absolute primary root registered by ``FACTORY_CLONE_DIR`` with
    a Git directory, or a sealed tree running as its stamped generation, is trusted.
    Full review clones, committed scratch repos, forged Git directories, nested
    extracts and unregistered copies are refused. Private XDG data homes and
    registered Git worktrees remain isolated and do not need primary identity.
    """

    def __init__(self, repo_root: Path) -> None:
        message = (
            f"Refusing to resolve the canonical data dir for {repo_root}: it is not the "
            f"registered primary source root or the tree of the image generation this process runs. "
            f"A Git directory or commit alone does not establish primary identity. Run from a "
            f"registered worktree (auto-isolates) or the installed primary clone, or set "
            f"XDG_DATA_HOME to a private directory for a sanctioned scratch entry point."
        )
        super().__init__(message)


def _nearest_git_entry(repo_root: Path) -> Path | None:
    """The first ``.git`` entry at *repo_root* or up its parent chain, if any."""
    for candidate in (repo_root, *repo_root.parents):
        git = candidate / ".git"
        if git.is_file() or git.is_dir():
            return git
    return None


def _is_sealed_generation_tree(repo_root: Path, env: Mapping[str, str]) -> bool:
    """*repo_root* sits in the baked tree of the image generation this very process runs.

    Both halves are required: the marker the image build wrote into the tree, and the
    ``FACTORY_GENERATION`` the image bakes into the process env — so a copy of a sealed tree
    run outside its image is not one.
    """
    running = env.get(GENERATION_ENV, "").strip()
    if not is_full_git_sha(running):
        return False
    for candidate in (repo_root, *repo_root.parents):
        try:
            return (candidate / GENERATION_MARKER).read_text(encoding="utf-8").strip() == running
        except OSError:
            continue
    return False


def _is_verified_primary(repo_root: Path, env: Mapping[str, str]) -> bool:
    registered = env.get(CLONE_DIR_ENV, "").strip()
    if registered and Path(registered).is_absolute() and repo_root.resolve() == Path(registered).resolve():
        git = _nearest_git_entry(repo_root)
        if git is not None and git.is_dir():
            return True
    return _is_sealed_generation_tree(repo_root, env)


def running_from_worktree(repo_root: Path) -> bool:
    """A git worktree has a ``.git`` *file*; a primary clone has a ``.git`` *dir*.

    Resolved against the NEAREST ``.git`` entry walking up from *repo_root*: a
    vendored core tree (``<fork>/vendor/teatree``) has no ``.git`` of its own,
    so the fork checkout that CONTAINS it decides. Without the walk-up, a git
    worktree of a vendoring fork read as "not a worktree" and its resident code
    resolved onto the true canonical data dir. No ``.git`` anywhere up the chain
    (an installed site-packages tree) stays "not a worktree".
    """
    git = _nearest_git_entry(repo_root)
    return git is not None and git.is_file()


def resolve_main_clone(repo_root: Path) -> Path | None:
    """Resolve *repo_root* to its primary clone, following a worktree pointer.

    A primary clone (``.git`` is a *dir*) resolves to itself. A git worktree
    (``.git`` is a *file* holding ``gitdir: <main>/.git/worktrees/<name>``)
    resolves back to the main clone the pointer names. Returns ``None`` when
    ``.git`` is neither, or the pointer cannot be parsed back to a ``.git``
    dir. The single source of truth mirrored by ``cli/setup.py`` and
    ``cli/doctor/plugin_repair.py``.
    """
    git = repo_root / ".git"
    if git.is_dir():
        return repo_root
    if git.is_file():
        match = re.match(r"^gitdir:\s*(.+)$", git.read_text().strip())
        if not match:
            return None
        # A relative ``gitdir:`` is resolved against the ``.git`` file's own
        # directory (git's gitfile convention), not the process cwd.
        pointer = Path(match.group(1))
        if not pointer.is_absolute():
            pointer = (repo_root / pointer).resolve()
        # `.git` points at `<main-clone>/.git/worktrees/<name>`; step up to the clone.
        main_git = pointer.parent.parent
        if main_git.name == ".git" and main_git.is_dir():
            return main_git.parent
    return None


def teatree_source_root() -> Path:
    """The directory holding teatree's own ``src/teatree`` package tree.

    Derived from this module's own on-disk location, so it is layout-independent:
    the repo root in a plain clone, and ``<repo>/vendor/teatree`` in a fork that
    vendors core. Deliberately NOT resolved through ``git rev-parse
    --show-toplevel`` — a vendored subtree has no ``.git`` of its own, so git
    reports the OUTER repo and the two layouts become indistinguishable. Any
    caller that needs "where does the teatree package live" must use this;
    callers that need the surrounding git working tree resolve it from here.
    """
    return Path(__file__).resolve().parents[2]


#: Written by the image build at the root of the archived tree it bakes.
GENERATION_MARKER = ".teatree-generation"


#: Where teatree's own root sits inside a fork that VENDORS core, as a path
#: prefix — ``""`` in a plain clone, this in a fork. A forge reports changed
#: files relative to the WORKING-TREE root, so any consumer classifying forge
#: paths against ``src/teatree/…`` literals must strip this first.
VENDORED_CORE_PREFIX = "vendor/teatree/"


def _worktree_isolation_root(home: Path) -> Path:
    """Sibling of the canonical data dir — never recursively scanned by it."""
    return home / ".local" / "share" / "teatree-worktrees"


def auto_isolated_worktrees_dir() -> Path:
    """Public accessor for the per-worktree auto-isolated env-dir root.

    The single root holding every auto-isolated per-worktree env dir; the clean-all
    reaper removes child dirs of it left behind when a checkout is gone.
    """
    return _worktree_isolation_root(Path.home())


#: Written inside each auto-isolated env dir, naming the checkout that owns it.
#: :func:`isolated_slug` is a one-way hash, so the resolver's checkout -> dir
#: mapping cannot be walked backwards: a reaper holding only the dir can at best
#: INFER which checkouts are still alive and hope its inference covers the same
#: population the resolver mints for. The stamp closes that by recording the
#: owner on the way in, so liveness becomes a fact the dir carries.
OWNER_STAMP_NAME = "owner-checkout.path"
#: The owner's :func:`~teatree.mount_identity.physical_location` as the birth venue saw it.
OWNER_LOCATION_NAME = "owner-checkout.location"


@dataclass(frozen=True, slots=True)
class IsolatedEnvDir:
    """One auto-isolated per-worktree env dir, and the owner stamp naming its checkout.

    The stamp is what makes the slug mapping invertible. Without it a reaper can
    only ask "is this slug in the set of checkouts I know about?" — an answer that
    is wrong whenever its population is narrower than the resolver's. With it the dir answers "this exact
    checkout owns me", and
    liveness is a one-line existence check needing no population agreement at all.
    """

    path: Path

    @property
    def owner(self) -> Path | None:
        """The checkout stamped into this dir, or ``None`` when unstamped/unreadable.

        ``None`` is "predates the stamp or could not be read", never "no owner" — a
        caller must fall back to its other evidence rather than read the absence as
        proof the dir is dead.
        """
        try:
            raw = (self.path / OWNER_STAMP_NAME).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return None
        return Path(raw) if raw else None

    @property
    def owner_location(self) -> str | None:
        """Where the owner physically lived when stamped, or ``None`` for a stamp predating the record."""
        try:
            raw = (self.path / OWNER_LOCATION_NAME).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return None
        return raw or None

    def open_for(self, repo_root: Path) -> None:
        """Bring this dir into existence owned by *repo_root*, stamped at birth."""
        self.stamp_owner(repo_root)

    def stamp_owner(self, repo_root: Path) -> None:
        """Record *repo_root* as this dir's owning checkout.

        Idempotent and crash-proof: an unchanged stamp is left alone, and any write
        error is swallowed — this runs at settings import, where a read-only or full
        filesystem must never turn a diagnostic aid into a failure to start.
        """
        stamp = self.path / OWNER_STAMP_NAME
        location = self.path / OWNER_LOCATION_NAME
        try:
            if not (stamp.is_file() and stamp.read_text(encoding="utf-8").strip() == str(repo_root)):
                self.path.mkdir(parents=True, exist_ok=True)
                stamp.write_text(f"{repo_root}\n", encoding="utf-8")
                location.unlink(missing_ok=True)
            # Never overwritten: a second venue's reading of the same spelling may name another directory.
            if self.owner_location is None and (where := physical_location(repo_root)):
                location.write_text(f"{where}\n", encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return


def isolated_slug(repo_root: Path) -> str:
    """The deterministic child-dir name an auto-isolated worktree env gets.

    The single source of truth for the per-worktree slug: a 12-char SHA-256
    prefix of the worktree checkout's absolute path. :func:`resolve_data_dir`
    builds the isolated dir from this, and the clean-all reaper hashes each
    live ``Worktree`` row's checkout path through it to learn which child dir
    that row owns — so the resolver and the reaper agree on the mapping.
    """
    return hashlib.sha256(str(repo_root).encode()).hexdigest()[:12]


def resolve_data_dir(*, env: dict[str, str], home: Path, repo_root: Path) -> ResolvedDataDir:
    """Resolve the teatree data dir and whether it was auto-isolated.

    Primary clone: ``$XDG_DATA_HOME/teatree`` (or ``~/.local/share/teatree``) —
    unchanged, ``auto_isolated=False``. Worktree code with no explicit
    ``XDG_DATA_HOME``: a deterministic per-worktree dir under the sibling
    ``teatree-worktrees`` root, ``auto_isolated=True``. Worktree code with an
    explicit sandbox ``XDG_DATA_HOME``: that sandbox, ``auto_isolated=False``
    (the caller chose it deliberately; never seed it). Worktree code resolving
    to the true canonical dir is refused — use ``t3`` (which isolates
    automatically) or fix the broken ``t3`` command and retry.
    """
    explicit = env.get("XDG_DATA_HOME")
    base = Path(explicit) if explicit else home / ".local" / "share"
    data_dir = base / "teatree"
    if not running_from_worktree(repo_root):
        sandboxed = bool(explicit) and data_dir.resolve() != (home / ".local" / "share" / "teatree").resolve()
        if repo_root != PRIMARY_CLONE_SENTINEL and not sandboxed and not _is_verified_primary(repo_root, env):
            raise UnverifiedCanonicalDbAccessError(repo_root)
        return ResolvedDataDir(data_dir, auto_isolated=False)
    if explicit:
        if data_dir.resolve() == (home / ".local" / "share" / "teatree").resolve():
            raise CanonicalDBFromWorktreeError(repo_root)
        return ResolvedDataDir(data_dir, auto_isolated=False)
    return ResolvedDataDir(_worktree_isolation_root(home) / isolated_slug(repo_root), auto_isolated=True)


def primary_data_dir(env: Mapping[str, str], home: Path | None = None) -> Path:
    """The PRIMARY data dir: where backups, the handover mirror, the mode override and every host-visible artifact live.

    Resolved against the primary-clone sentinel, so it is deliberately NOT the auto-isolated
    per-worktree :data:`DATA_DIR`: an artifact describing the *operator* rather than a checkout
    has exactly one instance.
    """
    return resolve_data_dir(
        env=dict(env), home=home if home is not None else Path.home(), repo_root=PRIMARY_CLONE_SENTINEL
    ).path


#: The repo root the running teatree code lives in — the checkout that owns its
#: env dir, and so the value stamped into it. Resolved through
#: :func:`teatree_source_root`, the one layout-independent spelling of this rule, so a
#: vendored core and a plain clone answer it the same way.
CODE_REPO_ROOT = teatree_source_root()


@functools.cache
def _resolved_data_dir() -> ResolvedDataDir:
    """Lazily resolve and cache this process's data dir — see ``__getattr__`` below.

    Deferred past import so merely IMPORTING this module can never raise
    :class:`UnverifiedCanonicalDbAccessError` on its own: a context with no intent to
    touch any data dir at all — the pre-push leak gate's sandboxed, ``.git``-less scan
    tree is the case that surfaced this — can import ``teatree.paths`` without the
    check ever running. The check still fires the moment something actually asks for
    :data:`DATA_DIR` which is the real point of risk.
    """
    return resolve_data_dir(env=dict(os.environ), home=Path.home(), repo_root=CODE_REPO_ROOT)


if TYPE_CHECKING:
    # Declares the lazy attributes' real types for static checkers — never bound at
    # runtime (TYPE_CHECKING is always False there), so `__getattr__` below still runs.
    DATA_DIR: Path
    DATA_DIR_AUTO_ISOLATED: bool


def __getattr__(name: str) -> object:
    """PEP 562 lazy module attributes for :data:`DATA_DIR`/:data:`DATA_DIR_AUTO_ISOLATED`."""
    if name == "DATA_DIR":
        return _resolved_data_dir().path
    if name == "DATA_DIR_AUTO_ISOLATED":
        return _resolved_data_dir().auto_isolated
    message = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(message)


def data_dir_root() -> Path:
    """The single root for teatree's on-disk data.

    ``T3_DATA_DIR`` wins — the explicit override every gate already honours — and
    otherwise :data:`DATA_DIR`, the XDG-resolved (and possibly worktree-isolated)
    canonical dir. :data:`DATA_DIR` deliberately does NOT read ``T3_DATA_DIR``
    (:func:`resolve_data_dir` keys on ``XDG_DATA_HOME``), so a caller that must honour
    the override needs this two-step and must not reach for :data:`DATA_DIR` directly.

    Resolved per call rather than at import, so a process that sets ``T3_DATA_DIR``
    after teatree is imported still gets the override. Reads :data:`DATA_DIR` through
    the module object (not the memo function directly) so a test's
    ``monkeypatch.setattr("teatree.paths.DATA_DIR", ...)`` — which writes into this
    module's own ``__dict__`` — is honoured instead of silently bypassed.
    """
    override = os.environ.get("T3_DATA_DIR")
    return Path(override) if override else sys.modules[__name__].DATA_DIR


# Checkout and generation-tree discovery (PathHelpers, get_data_dir) lives in teatree.path_helpers —
# a consumer of this module's resolution, kept out to stay under the module-health cap.
