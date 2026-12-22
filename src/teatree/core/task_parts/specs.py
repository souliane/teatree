import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Self

from teatree.core.task_parts.errors import PartSpecError

_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")


def globs_cover(globs: Sequence[str], file: str) -> bool:
    return any(PurePosixPath(file).full_match(glob) for glob in globs)


@dataclass(frozen=True, slots=True)
class PartSpec:
    name: str
    globs: tuple[str, ...]

    @classmethod
    def parse(cls, raw: str) -> Self:
        name, _, paths = raw.partition("=")
        name = name.strip()
        globs = tuple(glob for part in paths.split(",") if (glob := part.strip()))
        if not _NAME.fullmatch(name):
            msg = f"{raw!r}: a part needs a plain name (lowercase letters, digits and dashes) before the '='"
            raise PartSpecError(msg)
        if not globs:
            msg = f"{raw!r}: part {name} owns no paths; give name=glob[,glob...]"
            raise PartSpecError(msg)
        return cls(name, globs)
