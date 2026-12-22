"""Detect installed skills whose bytes no longer match the source they came from.

Skills install as dereferenced physical COPIES — one materialised tree under the
shared agent skills root, symlinked from each agent's own directory — never as
symlinks into a clone. That shape is deliberate on two counts: a clone sits on
whatever branch its owner last checked out, so linking would publish half-written
WIP to every agent on the box, and one materialised tree has to back several
agent front doors at once. The cost is that a copy is a SNAPSHOT with no way of
announcing that its source moved on, so a merged fix reaches nobody until each
person separately re-installs — silently, with nothing anywhere reporting the
gap.

This module is that announcement. Per skill it compares the bytes actually
installed against the bytes of the source the skill was installed FROM, and it does so:

*   **against the right source** — the split in :meth:`PublishedSkills.claims` is the
    installer's own: a name core's ``skills/`` ships belongs to core and is never
    compared with an outside source; a name ``apm.yml`` pins is compared with the
    pinned commit; any other name with the first declared source that publishes it;
*   **offline** — :mod:`teatree.provisioning.skill_tree` reads a ref's git objects
    directly, so no fetch, no checkout, and no working-tree state is touched (the
    clone may sit on a dirty feature branch and the answer is unaffected);
*   **without an install marker** — a bookkeeping file records only what ONE
    install path chose to write and says nothing about bytes that arrived by any
    other route, so the comparison reads the installed files themselves;
*   **fail-loud on "cannot tell"** — a missing clone, a pin whose commit the clone
    lacks, and a link that cannot be followed are reported as unverified rather than
    collapsed into agreement, because "the install matches" and "I could not
    check" are different answers.

A skill counts as absent only when the installer would have installed it: demanded
AND supplied by the source.
"""

import hashlib
import importlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator

from teatree.harness_skills import HarnessSkillPolicyError, normalize_harness_skill_name
from teatree.provisioning.skill_source import parse_skill_source, pinned_commit

if TYPE_CHECKING:
    from teatree.provisioning.skill_tree import SkillTree

_SKILL_FILE = "SKILL.md"
_FALLBACK_REFS = ("origin/main", "origin/master")


def _tree_reader() -> ModuleType:
    return importlib.import_module("teatree.provisioning.skill_tree")


class SkillSourceClone(BaseModel):
    """A clone whose reviewed ref supplies the skills installed on this box."""

    #: Human name for the source, used in the finding line (e.g. the repo slug).
    label: str = ""
    #: Candidate clone locations, first existing wins — a team clone lives
    #: somewhere different on every box, and one with no clone at all cannot be
    #: measured, which is reported rather than passed off as agreement.
    paths: list[str] = Field(default_factory=list)
    #: The reviewed ref. Empty resolves the clone's own ``origin/HEAD``, then the
    #: conventional fallbacks — never the working tree, which is somebody's WIP.
    ref: str = ""
    #: A git address the install clones when no path holds a clone, and fetches from every time; empty fetches nothing.
    url: str = ""
    #: Install every skill the source publishes, not only the ones a phase or a setting names.
    all_skills: bool = False

    @field_validator("url")
    @classmethod
    def _plain_address(cls, url: str) -> str:
        # The address is stored in the checkout's config and quoted in messages; the git login supplies the credential.
        parts = urlsplit(url)
        if url.startswith("-") or (parts.scheme in {"http", "https"} and "@" in parts.netloc):
            msg = "a skill source url is a plain git address: no leading dash and no user or token in an http(s) one"
            raise ValueError(msg)
        return url


@dataclass(frozen=True, slots=True)
class SkillDrift:
    """What one source clone says about the skills installed from it.

    *stale* and *absent* are kept apart because they are different failures with
    the same cause: stale bytes mean a merged fix never landed here, absent means
    a demanded skill the source publishes was never installed at all — the shape a
    lifecycle stage hits when it dispatches a skill this box does not have.
    *stale_pinned* is stale against the commit ``apm.yml`` pins; *unverified* names
    the skills whose bytes could not be vouched for, each with its reason.
    """

    label: str
    ref: str = ""
    stale: tuple[str, ...] = ()
    absent: tuple[str, ...] = ()
    stale_pinned: tuple[str, ...] = ()
    unverified: tuple[tuple[str, str], ...] = ()
    unmeasurable: str = ""
    #: Names this source publishes that core ships too: core's copy is the one loaded, so they are not compared.
    collisions: tuple[str, ...] = ()

    @property
    def is_clean(self) -> bool:
        return not (self.stale or self.absent or self.stale_pinned or self.unverified or self.unmeasurable)


def normalize_skill_name(name: str) -> str:
    """The key a skill name is matched on everywhere: namespace stripped, trimmed, casefolded."""
    return name.rsplit(":", 1)[-1].strip().casefold()


NOT_A_FOLDER_NAME = "its name cannot be a folder name"
OUTSIDE_ITS_FOLDER = "it names a file outside its own folder"


def folder_safe_name(name: str) -> bool:
    """Whether *name* can be a skill's folder: one plain path part, never ``.`` or ``..``."""
    try:
        return normalize_harness_skill_name(name) == name.casefold()
    except HarnessSkillPolicyError:
        return False


def contained_paths(files: Iterable[str]) -> bool:
    """Whether every path in *files* stays under its skill's folder: relative, with no ``..`` part."""
    return all(
        (path := PurePosixPath(relative)).parts and not path.is_absolute() and ".." not in path.parts
        for relative in files
    )


def placement_refusal(name: str, files: Iterable[str]) -> str:
    """Why a source's skill *name* with *files* cannot be read or written under a skills folder; empty when it can."""
    if not folder_safe_name(name):
        return NOT_A_FOLDER_NAME
    return "" if contained_paths(files) else OUTSIDE_ITS_FOLDER


@dataclass(frozen=True, slots=True)
class SkillClaims:
    """Who supplies each name a source publishes."""

    #: Casefolded name → published name, for the names this source supplies.
    supplied: dict[str, str]
    #: Published name → apm spec, for the names an ``apm.yml`` pin owns.
    pinned: dict[str, str]
    #: Published names core ships under the same name.
    collisions: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PublishedSkills:
    """What a source clone publishes at its reviewed ref — resolved ONCE, shared.

    The drift gate and the installer must agree on three things or they cannot
    converge: which clone is the source, which ref is reviewed, and which skills
    that ref publishes under which install names. Resolving them here, once, is
    what makes "install it" and "it is installed" the same question. A source that
    cannot be resolved carries *unmeasurable* and no names — the gate reports it
    UNVERIFIED and the installer declines, neither guessing.
    """

    label: str
    repo: Path | None = None
    ref: str = ""
    #: ``SKILL.md`` path → the install name its front matter declares.
    names: dict[str, str] = field(default_factory=dict)
    unmeasurable: str = ""
    tree: "SkillTree" = field(default_factory=lambda: _tree_reader().SkillTree())

    def claims(self, pins: Mapping[str, str], core: Iterable[str]) -> SkillClaims:
        """Split the published names into supplied-by-this-source and pinned; core-owned names are dropped."""
        pin_specs = {normalize_skill_name(name): spec for name, spec in pins.items()}
        core_names = {normalize_skill_name(name) for name in core}
        supplied: dict[str, str] = {}
        pinned: dict[str, str] = {}
        collisions: list[str] = []
        for name in sorted(set(self.names.values())):
            key = name.casefold()
            if key in pin_specs:
                pinned[name] = pin_specs[key]
            elif key in core_names:
                collisions.append(name)
            else:
                supplied[key] = name
        return SkillClaims(supplied=supplied, pinned=pinned, collisions=tuple(collisions))


def resolve_published_skills(clone: SkillSourceClone) -> PublishedSkills:
    """Locate *clone*, pick its reviewed ref, and read the skills it publishes there."""
    label = clone.label or (clone.paths[0] if clone.paths else "skill source")
    repo = first_existing_clone(clone.paths)
    if repo is None:
        listed = ", ".join(clone.paths) or "(none declared)"
        return PublishedSkills(label=label, unmeasurable=f"no clone at any declared path ({listed})")
    ref = _resolve_ref(repo, clone.ref)
    if not ref:
        return PublishedSkills(label=label, repo=repo, unmeasurable=f"no reviewed ref resolves in {repo}")
    tree = _tree_reader().read_skill_tree(repo, ref)
    if not tree.names:
        return PublishedSkills(label=label, repo=repo, ref=ref, unmeasurable=f"{ref} in {repo} lists no {_SKILL_FILE}")
    return PublishedSkills(label=label, repo=repo, ref=ref, names=tree.names, tree=tree)


def first_existing_clone(paths: list[str]) -> Path | None:
    for raw in paths:
        candidate = Path(raw).expanduser()
        if (candidate / ".git").exists():
            return candidate
    return None


def _resolve_ref(repo: Path, declared: str) -> str:
    """The reviewed ref to compare against; empty when none resolves.

    A declared ref wins. Otherwise the clone's own ``origin/HEAD`` (which
    survives a default-branch rename), then the conventional fallbacks.
    """
    candidates = [declared] if declared else []
    head = _tree_reader().git_read(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").strip()
    if head:
        candidates.append(head)
    candidates.extend(_FALLBACK_REFS)
    for ref in candidates:
        if _tree_reader().git_read(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").strip():
            return ref
    return ""


def _git_blob_sha(path: Path) -> str:
    """The sha a git blob of *path*'s bytes would have; empty when unreadable.

    Comparing hashes rather than contents means the source side needs no blob
    read at all — ``ls-tree`` already carries it.
    """
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    header = f"blob {len(data)}\0".encode()
    return hashlib.sha1(header + data, usedforsecurity=False).hexdigest()


def installed_matches(installed: Path, files: Mapping[str, str]) -> bool:
    return contained_paths(files) and all(_git_blob_sha(installed / relative) == sha for relative, sha in files.items())


class _PinUnreadableError(Exception):
    """The commit a pin names cannot be read from the clone."""


@dataclass(slots=True)
class _Findings:
    stale: list[str] = field(default_factory=list)
    absent: list[str] = field(default_factory=list)
    stale_pinned: list[str] = field(default_factory=list)
    unverified: dict[str, str] = field(default_factory=dict)

    def drift(self, published: PublishedSkills, collisions: tuple[str, ...]) -> SkillDrift:
        return SkillDrift(
            collisions=collisions,
            label=published.label,
            ref=published.ref,
            stale=tuple(sorted(self.stale)),
            absent=tuple(sorted(self.absent)),
            stale_pinned=tuple(sorted(self.stale_pinned)),
            unverified=tuple(sorted(self.unverified.items())),
        )


class SkillDriftGate:
    """Judge every skill declared sources publish against the copy installed from them.

    One gate serves a whole doctor run: the first declared source that supplies a name owns
    it (the order the installer runs in), so a later source publishing the same name reports
    nothing for it. Installed copies are looked up in *search_dirs* only — never in core's
    own ``skills/``, which resolves first for the loader but is not where an outside source's
    skill installs to. *core*, *pins* and *demanded* are names; the gate normalises them.
    """

    def __init__(
        self,
        *,
        search_dirs: Sequence[Path],
        pins: Mapping[str, str],
        core: Iterable[str],
        demanded: Iterable[str],
    ) -> None:
        self._search_dirs = list(search_dirs)
        self._pins = dict(pins)
        self._core = frozenset(core)
        self._demanded = frozenset(normalize_skill_name(name) for name in demanded)
        self._judged: set[str] = set()
        self._pinned_trees: dict[tuple[Path, str], SkillTree | None] = {}

    def measure(self, clone: SkillSourceClone) -> SkillDrift:
        published = resolve_published_skills(clone)
        if published.unmeasurable or published.repo is None:
            return SkillDrift(label=published.label, ref=published.ref, unmeasurable=published.unmeasurable)
        claims = published.claims(self._pins, self._core)
        findings = _Findings()
        for key, name in sorted(claims.supplied.items()):
            if key not in self._judged:
                self._judged.add(key)
                self._judge_supplied(published.tree, name, findings, demanded=key in self._demanded)
        for name, spec in sorted(claims.pinned.items()):
            self._judge_pinned(published.repo, name, spec, findings)
        return findings.drift(published, claims.collisions)

    def _installed_dirs(self, name: str) -> list[Path]:
        """Every copy of *name* in the install dirs, the one teatree loads first."""
        if not folder_safe_name(name):
            return []
        return [search_dir / name for search_dir in self._search_dirs if (search_dir / name / _SKILL_FILE).is_file()]

    def _installed_dir(self, name: str) -> Path | None:
        return next(iter(self._installed_dirs(name)), None)

    def _judge_supplied(self, tree: "SkillTree", name: str, findings: _Findings, *, demanded: bool) -> None:
        if refusal := placement_refusal(name, tree.files.get(name, {})):
            if demanded:
                findings.unverified[name] = refusal
            return
        copies = self._installed_dirs(name)
        if not copies:
            if demanded:
                findings.absent.append(name)
        elif name in tree.unverified:
            findings.unverified[name] = tree.unverified[name]
        elif not installed_matches(copies[0], tree.files[name]):
            findings.stale.append(name)
        elif older := [copy for copy in copies[1:] if not installed_matches(copy, tree.files[name])]:
            findings.unverified[name] = f"an older copy at {older[0]} differs from it and a harness still loads it"

    def _judge_pinned(self, repo: Path, name: str, spec: str, findings: _Findings) -> None:
        installed = self._installed_dir(name)
        key = name.casefold()
        if installed is None or key in self._judged:
            return
        try:
            files = self._pinned_files(repo, spec)
        except _PinUnreadableError as unreadable:
            findings.unverified[name] = str(unreadable)
            return
        self._judged.add(key)
        if not installed_matches(installed, files):
            findings.stale_pinned.append(name)

    def _pinned_files(self, repo: Path, spec: str) -> Mapping[str, str]:
        source = parse_skill_source(spec)
        commit = pinned_commit(spec)
        if source is None or not commit:
            msg = f"`{spec}` names no 40-hex commit to compare against"
            raise _PinUnreadableError(msg)
        tree = self._tree_at(repo, commit)
        if tree is None:
            msg = f"the pinned commit {commit[:12]} is not in this clone"
            raise _PinUnreadableError(msg)
        name = tree.by_directory.get(source.subpath)
        if name is None:
            msg = f"`{source.subpath}` is no skill at the pinned commit {commit[:12]}"
            raise _PinUnreadableError(msg)
        if name in tree.unverified:
            raise _PinUnreadableError(tree.unverified[name])
        return tree.files[name]

    def _tree_at(self, repo: Path, commit: str) -> "SkillTree | None":
        if (repo, commit) not in self._pinned_trees:
            present = _tree_reader().git_read(repo, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}").strip()
            self._pinned_trees[repo, commit] = _tree_reader().read_skill_tree(repo, commit) if present else None
        return self._pinned_trees[repo, commit]
