"""What a git ref publishes as skills — read from git objects, symlinks followed inside the repo.

Offline and read-only: ``git ls-tree`` / ``git grep`` / ``git cat-file`` read a ref directly, so no
fetch, no checkout and no working-tree state is touched. An installed skill is a dereferenced copy, so
the files a ref publishes are the bytes BEHIND its links: a ``SKILL.md`` link, a directory link and a
link inside a skill all contribute the blob they resolve to. A link that is absolute, leaves the repo,
points at nothing, cannot be read or cycles is refused, never followed, and the skill it belongs to
reads as unverified rather than as a pass.
"""

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from teatree.utils.run import run_allowed_to_fail

_SKILL_FILE = "SKILL.md"
_SYMLINK_MODE = "120000"
_GIT_TIMEOUT_SECONDS = 60
_MAX_LINK_HOPS = 8
_MAX_LINK_BLOBS_READ = 256

_ESCAPES_REPO = "leaves the repo"
_UNREADABLE = "could not be read"
_TOO_MANY_HOPS = "is a cycle or chains too many links"
_ABSOLUTE = "is absolute"
_DANGLING = "points at nothing"
_CYCLE = "is a cycle"


def git_read(repo: Path, *args: str) -> str:
    """Run a read-only git command in *repo*; empty string on any failure."""
    result = run_allowed_to_fail(
        ["git", "-C", str(repo), *args],
        expected_codes=None,
        timeout=_GIT_TIMEOUT_SECONDS,
    )
    return result.stdout if result.returncode == 0 else ""


@dataclass(frozen=True, slots=True)
class SkillTree:
    """The skills one ref publishes, links followed."""

    #: Every ``SKILL.md`` path, link-reached ones included → the install name its front matter declares.
    names: dict[str, str] = field(default_factory=dict)
    #: Install name → the skill's files (path relative to its directory → blob sha).
    files: dict[str, dict[str, str]] = field(default_factory=dict)
    #: Skill directory → install name, for a pin that names a subpath.
    by_directory: dict[str, str] = field(default_factory=dict)
    #: Install name (or the directory of a nameless ``SKILL.md`` link) → why its bytes cannot be vouched for.
    unverified: dict[str, str] = field(default_factory=dict)


def read_skill_tree(repo: Path, ref: str) -> SkillTree:
    """The skills *ref* publishes in *repo*; empty when git cannot list the ref."""
    return _TreeReader(repo, ref).read()


class _LinkRefusedError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _LinkCycleError(_LinkRefusedError):
    """A link expansion that reaches itself; it poisons every expansion enclosing it."""


class _TreeReader:
    def __init__(self, repo: Path, ref: str) -> None:
        self._repo = repo
        self._ref = ref
        self._blobs: dict[str, str] = {}
        self._link_shas: dict[str, str] = {}
        self._links: dict[str, str] = {}
        self._refused: dict[str, str] = {}

    def read(self) -> SkillTree:
        self._list_entries()
        self._read_link_targets()
        view = self._dereferenced()
        names = self._names(view)
        owned = self._owned_files(view, names)
        unverified = self._refusals_by_skill(names)
        by_name: dict[str, list[str]] = defaultdict(list)
        for path, name in names.items():
            by_name[name].append(path.removesuffix(_SKILL_FILE))
        files: dict[str, dict[str, str]] = {}
        by_directory: dict[str, str] = {}
        for name, directories in by_name.items():
            by_directory.update({directory.rstrip("/"): name for directory in directories})
            if len({tuple(sorted(owned[directory].items())) for directory in directories}) == 1:
                files[name] = owned[directories[0]]
            else:
                unverified.setdefault(name, f"it is published at {', '.join(sorted(directories))} with different bytes")
        return SkillTree(names=names, files=files, by_directory=by_directory, unverified=unverified)

    def _list_entries(self) -> None:
        for line in git_read(self._repo, "ls-tree", "-r", self._ref).splitlines():
            meta, _, path = line.partition("\t")
            fields = meta.split()
            expected_fields = 3
            if len(fields) != expected_fields or fields[1] != "blob":
                continue
            if fields[0] == _SYMLINK_MODE:
                self._link_shas[path] = fields[2]
            else:
                self._blobs[path] = fields[2]

    def _read_link_targets(self) -> None:
        shas = sorted(set(self._link_shas.values()))[:_MAX_LINK_BLOBS_READ]
        texts = {sha: git_read(self._repo, "cat-file", "blob", sha).rstrip("\n") for sha in shas}
        self._links = {path: texts[sha] for path, sha in self._link_shas.items() if texts.get(sha)}

    def _canonical(self, path: str) -> str:
        """*path* with every link along it replaced by what it points at."""
        resolved: list[str] = []
        pending = path.split("/")
        hops = 0
        while pending:
            part = pending.pop(0)
            if part in {"", "."}:
                continue
            if part == "..":
                if not resolved:
                    raise _LinkRefusedError(_ESCAPES_REPO)
                resolved.pop()
                continue
            resolved.append(part)
            here = "/".join(resolved)
            if here not in self._link_shas:
                continue
            target = self._links.get(here)
            hops += 1
            if target is None:
                raise _LinkRefusedError(_UNREADABLE)
            if hops > _MAX_LINK_HOPS:
                raise _LinkRefusedError(_TOO_MANY_HOPS)
            if target.startswith("/"):
                raise _LinkRefusedError(_ABSOLUTE)
            resolved.pop()
            pending = [*target.split("/"), *pending]
        return "/".join(resolved)

    def _expand(self, link: str, trail: tuple[str, ...], published_as: str = "") -> dict[str, str]:
        """The blobs *link* publishes, keyed by their path under *link*."""
        if link in trail or len(trail) > _MAX_LINK_HOPS:
            raise _LinkCycleError(_CYCLE)
        published_as = published_as or link
        target = self._canonical(link)
        if target in self._blobs:
            return {published_as: self._blobs[target]}
        prefix = f"{target}/" if target else ""
        reached = {
            f"{published_as}/{path.removeprefix(prefix)}": sha
            for path, sha in self._blobs.items()
            if path.startswith(prefix)
        }
        nested_links = [other for other in self._link_shas if other.startswith(prefix)]
        if not reached and not nested_links:
            raise _LinkRefusedError(_DANGLING)
        for nested in nested_links:
            published_nested = f"{published_as}/{nested.removeprefix(prefix)}"
            try:
                contents = self._expand(nested, (*trail, link), published_nested)
            except _LinkCycleError:
                raise
            except _LinkRefusedError as refusal:
                self._refused[published_nested] = f"link {published_nested} {refusal.reason}"
                continue
            reached.update(contents)
        return reached

    def _dereferenced(self) -> dict[str, str]:
        view = dict(self._blobs)
        for link in sorted(self._link_shas):
            try:
                view.update(self._expand(link, ()))
            except _LinkRefusedError as refusal:
                self._refused[link] = f"link {link} {refusal.reason}"
        return view

    def _names(self, view: Mapping[str, str]) -> dict[str, str]:
        real = self._real_names()
        by_blob = {self._blobs[path]: name for path, name in real.items()}
        names: dict[str, str] = {}
        for path in sorted(path for path in view if path.endswith(f"/{_SKILL_FILE}")):
            name = real.get(path) or by_blob.get(view[path])
            if not name:
                name = _declared_name(git_read(self._repo, "cat-file", "blob", view[path]))
                by_blob[view[path]] = name
            if name:
                names[path] = name
        return names

    def _real_names(self) -> dict[str, str]:
        """``SKILL.md`` path → the first non-empty ``name:`` value git finds in that blob.

        Only the FIRST ``name:`` per file counts — a later one belongs to an example inside the body.
        """
        names: dict[str, str] = {}
        for line in git_read(self._repo, "grep", "-n", "^name:", self._ref, "--", f"*/{_SKILL_FILE}").splitlines():
            # git grep over a ref emits `<ref>:<path>:<lineno>:name: <value>`.
            remainder = line.partition(":")[2]
            path, _, remainder = remainder.partition(":")
            remainder = remainder.partition(":")[2]
            value = remainder.partition(":")[2].strip().strip("\"'")
            if path and value and path not in names:
                names[path] = value
        return names

    @staticmethod
    def _owned_files(view: Mapping[str, str], names: Mapping[str, str]) -> dict[str, dict[str, str]]:
        """Skill directory → its own files; the deepest directory wins, so a nested skill keeps its files."""
        deepest_first = sorted({path.removesuffix(_SKILL_FILE) for path in names}, key=len, reverse=True)
        owned: dict[str, dict[str, str]] = {directory: {} for directory in deepest_first}
        for path, sha in view.items():
            for directory in deepest_first:
                if path.startswith(directory):
                    owned[directory][path.removeprefix(directory)] = sha
                    break
        return owned

    def _refusals_by_skill(self, names: Mapping[str, str]) -> dict[str, str]:
        """Each refused link charged to the skill it sits in, or to its directory when the link IS the ``SKILL.md``."""
        name_by_directory = {path.removesuffix(_SKILL_FILE): name for path, name in names.items()}
        deepest_first = sorted(name_by_directory, key=len, reverse=True)
        unverified: dict[str, str] = {}
        for link, reason in sorted(self._refused.items()):
            owner = next((directory for directory in deepest_first if link.startswith(directory)), None)
            if owner is not None:
                unverified.setdefault(name_by_directory[owner], reason)
            elif link.endswith(f"/{_SKILL_FILE}"):
                unverified.setdefault(link.removesuffix(f"/{_SKILL_FILE}"), reason)
        return unverified


def _declared_name(skill_md: str) -> str:
    for line in skill_md.splitlines():
        value = line.partition(":")[2].strip().strip("\"'") if line.startswith("name:") else ""
        if value:
            return value
    return ""
