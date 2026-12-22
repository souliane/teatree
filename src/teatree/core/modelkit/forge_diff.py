"""The changed and deleted paths in one paginated forge diff."""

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

    @property
    def paths(self) -> tuple[str, str]:
        return self.path, self.previous_path


def _read_path(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        msg = "the forge diff contains a file without a readable path"
        raise ValueError(msg)
    return value


def _changed_file(entry: RawAPIDict) -> _ChangedFile:
    if not isinstance(entry, dict):
        msg = "the forge diff contains a row without file data"
        raise TypeError(msg)
    path = _read_path(entry.get("new_path", entry.get("filename")))
    renamed = entry.get("renamed_file") is True or entry.get("status") == "renamed"
    previous = _read_path(entry.get("old_path", entry.get("previous_filename", None if renamed else path)))
    patch = None if entry.get("collapsed") or entry.get("too_large") else entry.get("diff", entry.get("patch"))
    return _ChangedFile(
        path,
        previous,
        entry.get("deleted_file") is True or entry.get("status") == "removed",
        patch if isinstance(patch, str) else None,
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

    def patches(self) -> dict[str, str | None]:
        return {path: file.patch for file in self._files for path in file.paths}
