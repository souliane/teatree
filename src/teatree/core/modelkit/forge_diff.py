"""The changed and deleted paths and the line counts in one paginated forge diff, in either forge's field names."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property

from teatree.core.modelkit.diff_scope import forge_listed
from teatree.types import RawAPIDict


@dataclass(frozen=True, slots=True)
class _ChangedFile:
    path: str
    previous_path: str
    deleted: bool
    patch: str | None
    counted: tuple[int, int] | None
    """The lines added and removed; ``None`` where the forge gave neither a count nor the diff."""

    @property
    def paths(self) -> tuple[str, str]:
        return self.path, self.previous_path

    @property
    def label(self) -> str:
        if self.deleted:
            return f"{self.path} (deleted)"
        return self.path if self.path == self.previous_path else f"{self.previous_path} => {self.path}"


@dataclass(frozen=True, slots=True)
class DiffStatistics:
    """What a diff changes: each file as a reader names it, and the line counts of the files that carry one."""

    files: tuple[str, ...]
    added: int
    removed: int
    uncounted: int


def _read_path(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        msg = "the forge diff contains a file without a readable path"
        raise ValueError(msg)
    return value


def _line_counts(entry: RawAPIDict, patch: str | None) -> tuple[int, int] | None:
    """GitHub counts a file itself, a withheld diff included; GitLab leaves the count to the diff."""
    added, removed = entry.get("additions"), entry.get("deletions")
    if type(added) is int and type(removed) is int:
        return added, removed
    if patch is None:
        return None
    lines = patch.splitlines()
    return sum(line.startswith("+") for line in lines), sum(line.startswith("-") for line in lines)


def _changed_file(entry: RawAPIDict) -> _ChangedFile:
    if not isinstance(entry, dict):
        msg = "the forge diff contains a row without file data"
        raise TypeError(msg)
    path = _read_path(entry.get("new_path", entry.get("filename")))
    renamed = entry.get("renamed_file") is True or entry.get("status") == "renamed"
    previous = _read_path(entry.get("old_path", entry.get("previous_filename", None if renamed else path)))
    read = None if entry.get("collapsed") or entry.get("too_large") else entry.get("diff", entry.get("patch"))
    patch = read if isinstance(read, str) else None
    return _ChangedFile(
        path,
        previous,
        entry.get("deleted_file") is True or entry.get("status") == "removed",
        patch,
        _line_counts(entry, patch),
    )


class ForgeDiff:
    def __init__(self, read: Callable[[], list[RawAPIDict]]) -> None:
        self._read = read

    @cached_property
    def _files(self) -> tuple[_ChangedFile, ...]:
        return tuple(map(_changed_file, self._read()))

    def paths(self) -> list[str]:
        return forge_listed(list(dict.fromkeys(path for file in self._files for path in file.paths)))

    def deleted(self) -> list[str]:
        surviving = {file.path for file in self._files if not file.deleted}
        return sorted({file.previous_path for file in self._files} - surviving)

    def statistics(self) -> DiffStatistics:
        counts = [file.counted for file in self._files if file.counted is not None]
        return DiffStatistics(
            files=tuple(file.label for file in self._files),
            added=sum(added for added, _ in counts),
            removed=sum(removed for _, removed in counts),
            uncounted=len(self._files) - len(counts),
        )

    def patches(self) -> dict[str, str | None]:
        return {path: file.patch for file in self._files for path in file.paths}
