"""Install the skills a declared source clone publishes.

An overlay declares two things about the skills it dispatches, and until now they
never met. ``stage_skills`` / ``companion_skills`` / ``pr_review_companion`` name
what every ticket loads; ``skill_source_clones`` names where those skills are
published. The first was gated, the second was measured — and *nothing installed
from it*. So an overlay could gate on skills its own provisioning surface never
supplied, and the failure was silent by construction: an unresolvable dispatch
loads nothing and the phase continues.

This module is the missing edge. It reads the SAME resolution the drift gate
reads (:func:`teatree.provisioning.skill_drift.resolve_published_skills`), so
"install it" and "it is installed" can never disagree about which clone, which
ref, or which install names are in play.

Two properties worth stating, because both were failure modes on the way here:

*   **The reviewed ref, never the working tree.** A clone sits on whatever branch
    its owner last checked out, so linking straight at it would serve WIP to every
    agent — and would make the drift gate compare a tree against itself. The ref is
    exported into a per-``(source, commit)`` cache directory, and the selected names are
    copied from there.
*   **Core and pins are never installed over.** A name core's own ``skills/`` ships or
    ``apm.yml`` pins is not taken from a source. Any other demanded name is copied from
    the reviewed ref into teatree's own folder, which no agent harness discovers, and put
    in place only when every byte matches the ref's blob shas; a newer commit reaches the
    box at the next start.
"""

import logging
import os
import shutil
import tarfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.provisioning.skill_drift import (
    NOT_A_FOLDER_NAME,
    SkillDrift,
    SkillSourceClone,
    folder_safe_name,
    installed_matches,
    normalize_skill_name,
    placement_refusal,
    resolve_published_skills,
)
from teatree.utils.run import run_allowed_to_fail

if TYPE_CHECKING:
    from teatree.provisioning.skill_tree import SkillTree

logger = logging.getLogger(__name__)

_ARCHIVE_TIMEOUT_SECONDS = 120
_STAMP = ".teatree-export-ref"
_PARTIAL_SUFFIX = ".partial."
_MAX_NAMED = 8


@dataclass(frozen=True, slots=True)
class InstallPolicy:
    """What narrows a source's demanded skills: apm pins it may not install over, core's names."""

    pinned: Mapping[str, str] = field(default_factory=dict)
    core: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class CloneInstall:
    """What one declared source contributed to teatree's installed-skills folder."""

    label: str
    ref: str = ""
    installed: tuple[str, ...] = ()
    already_loadable: tuple[str, ...] = ()
    unavailable: str = ""
    refused_pins: tuple[str, ...] = ()
    collisions: tuple[str, ...] = ()
    fetch_error: str = ""
    #: Skill name → why its installed bytes cannot be vouched for.
    unverified: tuple[tuple[str, str], ...] = ()
    #: Older copies of the skills placed here, removed from a harness folder they shadowed teatree's copy from.
    removed: tuple[str, ...] = ()

    @property
    def verified(self) -> bool:
        """Whether what this source installed is its current state, byte for byte."""
        return not self.unavailable and not self.fetch_error and not self.unverified

    def with_drift(self, drift: SkillDrift) -> "CloneInstall":
        """Fold in what the drift gate measured right after the install; one reason per name."""
        reasons = dict(self.unverified)
        for name in drift.stale:
            reasons.setdefault(name, f"its installed copy does not match {drift.ref}")
        for name in drift.stale_pinned:
            reasons.setdefault(name, "its installed copy does not match the commit apm.yml pins")
        for name, why in drift.unverified:
            reasons.setdefault(name, why)
        return replace(self, unverified=tuple(sorted(reasons.items())))

    def render(self) -> str:
        lines = [self._outcome()]
        if self.fetch_error:
            lines.append(f"WARN  Skill source {self.label} could not be fetched: {self.fetch_error}")
        if self.refused_pins:
            pins = ", ".join(f"`{spec}`" for spec in self.refused_pins)
            lines.append(
                f"WARN  Skill source {self.label} at {self.ref} publishes {pins}, which apm pins, so "
                f"it was not installed over them. Fix: remove it from the source, or bump the pin."
            )
        if self.collisions:
            lines.append(
                f"WARN  Skill source {self.label} at {self.ref} publishes {', '.join(self.collisions)} under a name "
                f"core ships, so core's copy is loaded and the source's is not installed. Fix: rename it in the source."
            )
        lines.extend(
            f"WARN  Skill {name} from {self.label} at {self.ref} is unverified: {why}." for name, why in self.unverified
        )
        lines.extend(f"OK    Removed the older copy at {path}, which shadowed teatree's copy." for path in self.removed)
        return "\n".join(lines)

    def _outcome(self) -> str:
        if self.unavailable:
            return f"WARN  Skill source {self.label} not provisioned: {self.unavailable}."
        where = f"Skill source {self.label} at {self.ref}"
        if not self.installed:
            if self.already_loadable:
                return f"OK    {where}: {len(self.already_loadable)} skill(s) already installed."
            return f"OK    {where}: no demanded skills published."
        sample = ", ".join(self.installed[:_MAX_NAMED])
        more = f" (+{len(self.installed) - _MAX_NAMED} more)" if len(self.installed) > _MAX_NAMED else ""
        return (
            f"OK    {where}: installed {len(self.installed)} skill(s) — {sample}{more}; "
            f"{len(self.already_loadable)} already installed."
        )


def _demanded(names: set[str]) -> set[str]:
    return {normalize_skill_name(name) for name in names if name.strip()}


def _export_ref(repo: Path, ref: str, destination: Path) -> bool:
    """Materialise *ref* of *repo* under *destination*; ``False`` when it fails.

    Staged INSIDE the destination's own directory, never a system temp dir: the
    final step is a rename, and a data dir on a different filesystem from ``/tmp``
    (every container bind-mount) makes a cross-device rename raise. ``git archive``
    writes a tar rather than a pipe because the archive is binary and the command
    runner decodes stdout as text. The stamp makes re-export a no-op, so the
    entrypoint's every-start ``t3 setup`` costs one ``stat`` after the first run.
    """
    if (destination / _STAMP).is_file():
        return True
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = destination.with_name(f"{destination.name}{_PARTIAL_SUFFIX}{os.getpid()}")
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    try:
        archive = staging / "source.tar"
        result = run_allowed_to_fail(
            ["git", "-C", str(repo), "archive", "--format=tar", "-o", str(archive), ref],
            expected_codes=None,
            timeout=_ARCHIVE_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            logger.warning("Could not export %s from %s: %s", ref, repo, result.stderr.strip())
            return False
        tree = staging / "tree"
        tree.mkdir()
        with tarfile.open(archive) as tar:
            tar.extractall(tree, members=[member for member in tar if _kept(member, tree)], filter="data")
        archive.unlink()
        # An export that died before stamping leaves a directory that would
        # otherwise be trusted forever. It has no stamp, so it is provably
        # incomplete: replace it rather than reading half a source tree.
        if destination.exists():
            shutil.rmtree(destination)
        tree.rename(destination)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    (destination / _STAMP).write_text(f"{ref}\n", encoding="utf-8")
    return True


def _kept(member: tarfile.TarInfo, tree: Path) -> bool:
    """Whether the data filter keeps *member*; a refused one is left out, and the skill tree marks its skill."""
    try:
        tarfile.data_filter(member, str(tree))
    except tarfile.FilterError:
        return False
    return True


def _cache_name(label: str, repo: Path, ref: str) -> str:
    """``<slug>@<commit>`` — per source AND per commit, like the apm-source cache."""
    commit = run_allowed_to_fail(
        ["git", "-C", str(repo), "rev-parse", f"{ref}^{{commit}}"],
        expected_codes=None,
        timeout=_ARCHIVE_TIMEOUT_SECONDS,
    )
    resolved = commit.stdout.strip() if commit.returncode == 0 else ""
    slug = label.replace("/", "-").replace(" ", "-")
    return f"{slug}@{resolved or ref.replace('/', '-')}"


def _put_in_place(export: Path, published_at: str, files: Mapping[str, str], target: Path, ref: str) -> str:
    """Copy *files* beside *target* and rename them in when every byte matches; else why not."""
    root = export.resolve()
    staging = target.with_name(f"{target.name}{_PARTIAL_SUFFIX}{os.getpid()}")
    if staging.is_symlink():
        staging.unlink()
    shutil.rmtree(staging, ignore_errors=True)
    try:
        for relative in files:
            real = (export / published_at / relative).resolve()
            if not real.is_relative_to(root):
                return "a link in it points outside the source"
            (staging / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(real, staging / relative)
        if not installed_matches(staging, files):
            return f"the copy taken from {ref} does not match it, so it was not put in place"
        if target.exists():
            shutil.rmtree(target)
        staging.rename(target)
    except OSError as error:
        return f"it could not be copied into place ({error.strerror or error})"
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return ""


@dataclass(slots=True)
class _Placed:
    installed: list[str] = field(default_factory=list)
    already: list[str] = field(default_factory=list)
    unverified: dict[str, str] = field(default_factory=dict)


def _refusal(tree: "SkillTree", name: str, destination: Path, ref: str) -> str:
    if name in tree.unverified:
        return tree.unverified[name]
    if name not in tree.files:
        return f"{ref} lists no files for it"
    if refusal := placement_refusal(name, tree.files[name]):
        return refusal
    return "" if _directly_in(destination, name) else NOT_A_FOLDER_NAME


def _directly_in(folder: Path, name: str) -> bool:
    """Whether *name* is a plain folder name whose entry is *folder*'s own child, not a link leading elsewhere."""
    entry = folder / name
    return folder_safe_name(name) and not entry.is_symlink() and entry.resolve().parent == folder.resolve()


def remove_shadowing_copies(outcome: CloneInstall, roots: Sequence[Path]) -> CloneInstall:
    """Remove each harness folder's own copy of a skill this outcome placed in teatree's folder; links stay."""
    removed: list[str] = []
    for name in (*outcome.installed, *outcome.already_loadable):
        for root in roots:
            if (root / name).is_dir() and _directly_in(root, name):
                shutil.rmtree(root / name)
                removed.append(str(root / name))
    return replace(outcome, removed=tuple(removed))


def _place(export: Path, tree: "SkillTree", names: list[str], destination: Path, ref: str) -> _Placed:
    placed = _Placed()
    for name in names:
        if why := _refusal(tree, name, destination, ref):
            placed.unverified[name] = why
            continue
        files, target = tree.files[name], destination / name
        if target.is_dir() and installed_matches(target, files):
            placed.already.append(name)
            continue
        published_at = min(directory for directory, owner in tree.by_directory.items() if owner == name)
        if why := _put_in_place(export, published_at, files, target, ref):
            placed.unverified[name] = why
        else:
            placed.installed.append(name)
    return placed


def install_published_skills(
    clone: SkillSourceClone,
    *,
    cache_root: Path,
    destination: Path,
    demand_names: set[str],
    policy: InstallPolicy,
) -> CloneInstall:
    if not clone.all_skills and not _demanded(demand_names):
        return CloneInstall(label=clone.label or "skill source")

    published = resolve_published_skills(clone)
    if published.unmeasurable or published.repo is None:
        return CloneInstall(label=published.label, ref=published.ref, unavailable=published.unmeasurable)

    demanded = _demanded(demand_names | (set(published.names.values()) if clone.all_skills else set()))
    claims = published.claims(policy.pinned, policy.core)
    refused = tuple(sorted(spec for name, spec in claims.pinned.items() if name.casefold() in demanded))
    collisions = tuple(name for name in claims.collisions if name.casefold() in demanded)
    selected = sorted(claims.supplied[key] for key in demanded if key in claims.supplied)
    found = CloneInstall(label=published.label, ref=published.ref, refused_pins=refused, collisions=collisions)
    if not selected:
        return found

    export = cache_root / _cache_name(published.label, published.repo, published.ref)
    if not _export_ref(published.repo, published.ref, export):
        return replace(found, unavailable=f"could not export {published.ref} from {published.repo}")

    destination.mkdir(parents=True, exist_ok=True)
    placed = _place(export, published.tree, selected, destination.resolve(), published.ref)
    return replace(
        found,
        installed=tuple(placed.installed),
        already_loadable=tuple(placed.already),
        unverified=tuple(sorted(placed.unverified.items())),
    )
