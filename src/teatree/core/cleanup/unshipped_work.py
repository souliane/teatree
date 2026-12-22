"""Capture what a checkout holds that exists nowhere else, before anything may reap it.

The snapshot reads staged, unstaged, untracked, and ignored files plus commits
absent from live remote heads. It writes those observations into the salvage
bundle shape (``<name>.uncommitted.patch`` / ``.commits.patch`` / ``.files`` /
``.meta``) and writes a durable :class:`UnshippedWorkRecord`.

The probe is read-only; removal paths consume its result through one shared proof.

``git diff`` compares the working tree to the INDEX, so a checkout whose whole
delta is STAGED reports zero bytes while holding real work. Every probe here is
therefore anchored on a revision (``git diff HEAD``) or on ``git status``.

The patches are captured VERBATIM — never through ``git.run_strict``, whose
``.strip()`` leaves a patch ``git apply`` rejects as corrupt — and read
back by ``t3 <overlay> workspace restore``, which is what keeps that contract
honest instead of an operator discovering it mid-recovery.
"""

import hashlib
import logging
import os
import shutil
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TypedDict

from teatree.core.cleanup.ignored_files import ignored_unregenerable
from teatree.core.modelkit.db_retry import retry_on_locked
from teatree.core.models import UnshippedWorkRecord
from teatree.core.worktree.checkout_liveness import wrong_venue_reason
from teatree.path_helpers import get_data_dir
from teatree.paths import isolated_slug
from teatree.utils import git
from teatree.utils.git_sync import remote_head_shas
from teatree.utils.run import CommandFailedError

logger = logging.getLogger(__name__)

ARTIFACT_NAMESPACE = "unshipped-work"
UNCOMMITTED_SUFFIX = ".uncommitted.patch"
COMMITS_SUFFIX = ".commits.patch"
FILES_SUFFIX = ".files"
PARTIAL_UNCOMMITTED_SUFFIX = ".partial.uncommitted.patch"
PARTIAL_COMMITS_SUFFIX = ".partial.commits.patch"
#: The distinct key an unreadable probe writes to, so it never lands on content.
UNREADABLE_SUFFIX = ".unreadable"
_INDEX_AWARE_BASE = "HEAD"
# A porcelain entry whose status is a rename/copy carries a SECOND path field.
_RENAME_STATUS = frozenset("RC")
MAX_IGNORED_PATCH_BYTES = 8 * 1024 * 1024
COMMIT_PATCH_BATCH_SIZE = 128


@dataclass(frozen=True, slots=True)
class UnshippedWork:
    """One checkout's unshipped delta: the dirty paths, the patches, the unpushed tips.

    ``unreadable`` carries why the probe could not complete, and counts as work:
    a checkout whose state could not be read has not been proven empty.
    """

    dirty_paths: list[str] = field(default_factory=list)
    uncommitted_patch: str = ""
    unpushed_commits: list[str] = field(default_factory=list)
    commits_patch: str = ""
    unreadable: str = ""
    ignored_paths: list[str] = field(default_factory=list)
    remote_unverified: bool = False
    live_refs: tuple[str, ...] = ()
    head_missing: bool = False

    @property
    def exists(self) -> bool:
        return bool(self.dirty_paths or self.unpushed_commits or self.unreadable)


def _porcelain_paths(checkout: Path) -> list[str]:
    """The paths ``git status`` reports — staged, modified, renamed, and untracked alike.

    Read from the NUL-terminated form, whose records are ``XY <path>`` with a
    rename's two endpoints in two adjacent fields — both endpoints are part of
    the delta, so both are recorded. The text form would C-quote a path holding
    a space and collapse a rename to ``old -> new``, neither of which names a
    file on disk.
    """
    fields = [f for f in git.status_porcelain_z_strict(str(checkout)).split("\0") if f]
    paths: list[str] = []
    expect_rename_source = False
    for entry in fields:
        if expect_rename_source:
            paths.append(entry)
            expect_rename_source = False
            continue
        paths.append(entry[3:])
        expect_rename_source = not _RENAME_STATUS.isdisjoint(entry[:2])
    return sorted({path for path in paths if path})


def _commits_patch(checkout: Path, commits: list[str]) -> str:
    """The full patch of ``commits`` (``"<sha> <subject>"`` lines), oldest first."""
    if not commits:
        return ""
    shas = [line.split(maxsplit=1)[0] for line in reversed(commits)]
    return "".join(
        git.run_strict_verbatim(
            repo=str(checkout),
            args=[
                "log",
                "-p",
                "--binary",
                "--no-walk=unsorted",
                *shas[start : start + COMMIT_PATCH_BATCH_SIZE],
                "--src-prefix=a/",
                "--dst-prefix=b/",
            ],
        )
        for start in range(0, len(shas), COMMIT_PATCH_BATCH_SIZE)
    )


def _uncommitted_patch(checkout: Path, ignored_paths: list[str], base_ref: str = _INDEX_AWARE_BASE) -> str:
    """The staged + unstaged + untracked delta, as a patch ``git apply`` restores.

    Untracked content is IN scope: the bundle is the last copy of the work, and a
    ``force`` delete would otherwise keep the filename and drop the file. The
    untracked-inclusive route needs a ``read-tree`` and an ``add -N`` against a
    throwaway index; if either is refused, degrade to the tracked-only delta
    rather than report the whole checkout unreadable.
    """
    try:
        return git.full_worktree_diff(str(checkout), base_ref, also=ignored_paths)
    except CommandFailedError:
        if ignored_paths:
            raise
        return _tracked_patch(checkout, base_ref)


def _capturable_ignored(checkout: Path, paths: list[str]) -> tuple[list[str], list[str]]:
    included: list[str] = []
    omitted: list[str] = []
    total = 0
    for path in paths:
        size = (checkout / path).lstat().st_size
        if total + size > MAX_IGNORED_PATCH_BYTES:
            omitted.append(path)
        else:
            included.append(path)
            total += size
    return included, omitted


def _tracked_patch(checkout: Path, base_ref: str) -> str:
    return git.run_strict_verbatim(
        repo=str(checkout), args=["diff", base_ref, "--binary", "--src-prefix=a/", "--dst-prefix=b/"]
    )


def _ignored_paths_or_error(checkout: Path) -> tuple[list[str], str]:
    try:
        return ignored_unregenerable(checkout), ""
    except OSError as exc:
        return [], f"{checkout}: could not inspect ignored files ({exc})"


def _live_unpushed_commits(
    checkout: Path, local: list[str], base_ref: str = _INDEX_AWARE_BASE
) -> tuple[list[str], bool, tuple[str, ...]]:
    output = git.run_strict(
        repo=str(checkout), args=["for-each-ref", "--format=%(refname) %(objectname)", "refs/remotes"]
    )
    refs: dict[str, list[tuple[str, str, str]]] = {}
    for line in output.splitlines():
        ref, sha = line.split(" ", 1)
        if ref.startswith("refs/remotes/") and "/" in ref[len("refs/remotes/") :]:
            remote, branch = ref[len("refs/remotes/") :].split("/", 1)
            if branch != "HEAD":
                refs.setdefault(remote, []).append((branch, ref, sha))
    live: list[str] = []
    answered = False
    for remote, entries in refs.items():
        try:
            present = remote_head_shas(str(checkout), (branch for branch, _, _ in entries), remote=remote)
        except git.RemoteReadError:
            continue
        answered = True
        live.extend(ref for branch, ref, sha in entries if present.get(branch) == sha)
    if not answered:
        return local, True, ()
    output = git.run_strict(repo=str(checkout), args=["log", base_ref, "--not", *live, "--oneline"])
    return [line for line in output.splitlines() if line.strip()], False, tuple(live)


def probe_unshipped_work(checkout: Path, *, base_ref: str = _INDEX_AWARE_BASE) -> UnshippedWork:
    """Read ``checkout``'s unshipped delta without mutating it.

    Read-only on purpose: the checkout may be KEPT and may hold a live agent, so
    its own index is never touched — the ``git add -N`` that folds untracked files
    into the patch runs against a throwaway index instead (:func:`_uncommitted_patch`).
    A path that is not there holds nothing; only a PRESENT checkout git cannot
    read is ``unreadable``.

    The venue is asked BEFORE git, because git cannot distinguish the two things
    that stop it reading a checkout: a repository that is broken, and one whose
    admin dir belongs to another execution context. ``t3`` runs in Docker,
    so every container-created checkout reads as the first from the host — and a
    repository verdict sends the operator hunting for corruption instead of
    re-probing from the context that owns it.
    """
    if not checkout.is_dir():
        return UnshippedWork()
    venue = wrong_venue_reason(checkout)
    if venue:
        return UnshippedWork(unreadable=venue)
    if not git.check(repo=str(checkout), args=["rev-parse", "--verify", "--quiet", base_ref]):
        return UnshippedWork(unreadable=f"{checkout}: no resolvable HEAD to diff against", head_missing=True)
    try:
        ignored_paths, partial_error = _ignored_paths_or_error(checkout)
        if base_ref == _INDEX_AWARE_BASE:
            dirty_paths = sorted(set(_porcelain_paths(checkout)) | set(ignored_paths))
        else:
            changed = git.run_strict(repo=str(checkout), args=["diff", "--name-only", "-z", base_ref])
            untracked = git.run_strict(repo=str(checkout), args=["ls-files", "-z", "--others", "--exclude-standard"])
            dirty_paths = sorted((set(changed.split("\0")) | set(untracked.split("\0")) | set(ignored_paths)) - {""})
        included_ignored, omitted_ignored = _capturable_ignored(checkout, ignored_paths)
        if omitted_ignored:
            reason = f"ignored content exceeds {MAX_IGNORED_PATCH_BYTES} bytes: {', '.join(omitted_ignored)}"
            logger.info("%s: %s", checkout, reason)
        try:
            uncommitted_patch = _uncommitted_patch(checkout, included_ignored, base_ref)
        except (CommandFailedError, OSError) as exc:
            if not included_ignored:
                raise
            reason = f"{checkout}: could not include ignored content ({exc})"
            partial_error = f"{partial_error}; {reason}" if partial_error else reason
            try:
                uncommitted_patch = git.full_worktree_diff(str(checkout), base_ref)
            except CommandFailedError:
                uncommitted_patch = _tracked_patch(checkout, base_ref)
        local_unpushed = git.commits_absent_from_all_remotes(str(checkout), base_ref)
        unpushed_commits, remote_unverified, live_refs = _live_unpushed_commits(checkout, local_unpushed, base_ref)
        commits_patch = _commits_patch(checkout, unpushed_commits)
    except (CommandFailedError, OSError) as exc:
        return UnshippedWork(unreadable=f"{checkout}: could not read unshipped work ({exc})")
    return UnshippedWork(
        dirty_paths=dirty_paths,
        uncommitted_patch=uncommitted_patch,
        unpushed_commits=unpushed_commits,
        commits_patch=commits_patch,
        unreadable=partial_error,
        ignored_paths=ignored_paths,
        remote_unverified=remote_unverified,
        live_refs=live_refs,
    )


def bundle_path(artifact_prefix: str, suffix: str) -> Path:
    """The bundle file for ``suffix`` — concatenated, never :meth:`Path.with_suffix`.

    ``with_suffix`` would REPLACE an existing one, so a checkout named ``fix-v1.2``
    would silently lose its ``.2``.
    """
    return Path(f"{artifact_prefix}{suffix}")


def _keep_replaced_bundle(prefix: Path) -> None:
    """Copy the bundle about to be rewritten to ``history/<digest>/`` once, so no pass loses the bytes it replaces.

    Every pass writes the same prefix in place (dispatch capture, cleanup, orphan sweep), so the
    first capture of a dirty checkout would otherwise be gone as soon as another pass saw it edited.
    """
    try:
        replaced = sorted(prefix.parent.glob(f"{prefix.name}.*"))
        if not replaced:
            return
        digest = hashlib.sha256(b"".join(part.read_bytes() for part in replaced)).hexdigest()[:16]
        kept = prefix.parent / "history" / digest
        if kept.exists():
            return
        staging = kept.with_suffix(".partial")
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        for part in replaced:
            shutil.copy2(part, staging / part.name)
        staging.rename(kept)
    except OSError:
        logger.exception("unshipped-work: could not keep the bundle %s replaces", prefix)


def _write_bundle(prefix: Path, checkout: Path, branch: str, work: UnshippedWork) -> None:
    """Write complete artifacts only after a complete read; keep partial patches separate.

    A read this venue could not complete proves nothing about the delta, so its empty
    patches must never land on top of a good capture: the same checkout can be swept
    from a venue that cannot resolve its gitdir. The cause goes to its own key, which a
    later successful read clears.
    """
    prefix.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    prefix.parent.chmod(0o700)
    _keep_replaced_bundle(prefix)
    marker = bundle_path(str(prefix), UNREADABLE_SUFFIX)
    if work.unreadable:
        _write_private(marker, f"{work.unreadable}\n")
        if work.uncommitted_patch:
            _write_private(bundle_path(str(prefix), PARTIAL_UNCOMMITTED_SUFFIX), work.uncommitted_patch)
        if work.commits_patch:
            _write_private(bundle_path(str(prefix), PARTIAL_COMMITS_SUFFIX), work.commits_patch)
        return
    meta = f"worktree={checkout}\nbranch={branch}\ndirty={len(work.dirty_paths)} ahead={len(work.unpushed_commits)}\n"
    for suffix, content in (
        (UNCOMMITTED_SUFFIX, work.uncommitted_patch),
        (COMMITS_SUFFIX, work.commits_patch),
        (FILES_SUFFIX, "".join(f"{path}\n" for path in work.dirty_paths)),
        (".meta", meta),
    ):
        _write_private(bundle_path(str(prefix), suffix), content)
    marker.unlink(missing_ok=True)
    bundle_path(str(prefix), PARTIAL_UNCOMMITTED_SUFFIX).unlink(missing_ok=True)
    bundle_path(str(prefix), PARTIAL_COMMITS_SUFFIX).unlink(missing_ok=True)


def _write_private(path: Path, content: str) -> None:
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.ftruncate(fd, 0)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            fd = -1
            stream.write(content)
    finally:
        if fd >= 0:
            os.close(fd)


class RecordDefaults(TypedDict, total=False):
    """The ``update_or_create`` defaults for one capture — partial by design.

    An unreadable read omits the delta keys rather than writing them empty, so
    ``update_or_create`` leaves the last good capture's values in place.
    """

    branch: str
    overlay: str
    dirty_paths: list[str]
    unpushed_commits: list[str]
    artifact_prefix: str
    unreadable: str


def _record_defaults(branch: str, overlay: str, prefix: Path | None, work: UnshippedWork) -> RecordDefaults:
    """The row fields to write — an unreadable read updates the cause, never the delta.

    Blanking ``dirty_paths``/``unpushed_commits`` because THIS venue could not
    read the checkout discards the last successful capture's account of what is
    in there, which is the only account anything has.
    """
    if work.unreadable or prefix is None:
        partial: RecordDefaults = {"unreadable": work.unreadable}
        if prefix is not None:
            partial["artifact_prefix"] = str(prefix)
        # A blank branch/overlay is "the caller did not say", not "it has none".
        if branch:
            partial["branch"] = branch
        if overlay:
            partial["overlay"] = overlay
        return partial
    return {
        "branch": branch,
        "overlay": overlay,
        "dirty_paths": work.dirty_paths,
        "unpushed_commits": work.unpushed_commits,
        "artifact_prefix": str(prefix),
        "unreadable": "",
    }


def _record_capture(
    checkout: Path, branch: str, overlay: str, prefix: Path | None, work: UnshippedWork
) -> UnshippedWorkRecord:
    record, _ = UnshippedWorkRecord.objects.update_or_create(
        checkout_path=str(checkout),
        defaults=dict(_record_defaults(branch, overlay, prefix, work)),
    )
    return record


def _bundle_prefix(root: Path, checkout: Path) -> Path:
    # The path slug, not the bare dir name: two tickets' worktrees of one repo
    # share a leaf name and would otherwise overwrite each other's bundle.
    return root / f"{checkout.name}-{isolated_slug(checkout)}"


def write_salvage_bundle(checkout: Path, *, branch: str, root: Path) -> Path | None:
    """Write ``checkout``'s bundle under *root* without touching its durable record; its prefix, or ``None``."""
    work = probe_unshipped_work(checkout)
    if not work.exists or work.unreadable:
        return None
    prefix = _bundle_prefix(root, checkout)
    try:
        _write_bundle(prefix, checkout, branch, work)
    except OSError:
        logger.exception("unshipped-work: could not write the salvage bundle for %s", checkout)
        return None
    return prefix


def _capture(checkout: Path, branch: str, overlay: str, artifact_root: Path | None) -> UnshippedWorkRecord | None:
    from teatree.core.overlay_loader import get_all_overlays

    offered = (overlay.cleanup_proof for overlay in get_all_overlays().values())
    cleanup_proof = next((hook for hook in offered if hook is not None), None)
    work = cleanup_proof.probe(checkout) if cleanup_proof is not None else probe_unshipped_work(checkout)
    if not work.exists:
        return None
    root = artifact_root if artifact_root is not None else get_data_dir(ARTIFACT_NAMESPACE)
    prefix = _bundle_prefix(root, checkout)
    bundle_written = True
    try:
        _write_bundle(prefix, checkout, branch, work)
    except OSError as exc:
        logger.exception("unshipped-work: could not write the salvage bundle for %s", checkout)
        bundle_written = False
        reason = f"{checkout}: could not write salvage bundle ({exc})"
        work = replace(work, unreadable=f"{work.unreadable}; {reason}" if work.unreadable else reason)
    # Many agents write the control DB at once, so a momentary lock wait here is routine, not a failure.
    return retry_on_locked(lambda: _record_capture(checkout, branch, overlay, prefix if bundle_written else None, work))


def capture_unshipped_work(
    checkout: Path,
    *,
    branch: str = "",
    overlay: str = "",
    artifact_root: Path | None = None,
) -> UnshippedWorkRecord | None:
    """Snapshot ``checkout``'s unshipped work to disk + a durable row; ``None`` when nothing was recorded.

    Non-raising by construction, and that is load-bearing rather than tidy: every
    caller places this AHEAD of its disposition — ahead of the ``force=True``
    hard delete's guards, and inside a sweep that must classify every remaining
    checkout — so an exception here would turn an observation into the crash that
    wedges the teardown. A capture that breaks cleanup is worse than no capture.

    A transient lock failure is retried (:func:`retry_on_locked`);
    every other failure — an unwritable artifact root, an unmigrated or genuinely
    stuck control DB, an unreadable checkout — is logged with its traceback and
    degrades to ``None``, so the disposition proceeds uncaptured rather than not
    at all. A bundle that cannot be written still leaves the durable row.
    """
    try:
        return _capture(checkout, branch, overlay, artifact_root)
    except Exception:
        logger.exception(
            "unshipped-work: could not capture %s — it goes unobserved; the disposition continues", checkout
        )
        return None


__all__ = [
    "ARTIFACT_NAMESPACE",
    "COMMITS_SUFFIX",
    "FILES_SUFFIX",
    "UNCOMMITTED_SUFFIX",
    "UNREADABLE_SUFFIX",
    "UnshippedWork",
    "bundle_path",
    "capture_unshipped_work",
    "probe_unshipped_work",
    "write_salvage_bundle",
]
