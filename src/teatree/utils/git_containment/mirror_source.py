"""The checkout a repository copy is filled from, as the git that serves the fill reads it.

The fill names the checkout's common git directory itself, never the checkout, so a ``.git`` file or link written
later changes nothing about which repository serves it. That serving git reads the repository's own configuration
and object store, so what shapes what it sends is refused: upload, transfer and pack settings, includes, repository
extensions, a store that fetches missing objects from elsewhere, and object stores it borrows from. The same reading
is taken before the fill and after it.
"""

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from teatree.deploy_roles import in_control_plane
from teatree.utils.git_containment import keying
from teatree.utils.git_containment.drift import Quarantine
from teatree.utils.git_containment.repository import GuardRefusalError, git_directories, refusal, repository_entries

#: Keys the serving git honours from the repository it serves; none of them can be overridden from the fetching side.
SERVED_KEYS: Final = re.compile(
    r"^((uploadpack|uploadpackfilter|transfer|pack|feature|include|includeif)\..+"
    r"|extensions\.(?!worktreeconfig$).+"
    r"|core\.(compression|loosecompression|bigfilethreshold|packedgitlimit|packedgitwindowsize|deltabasecachelimit"
    r"|alternaterefscommand|alternaterefsprefixes)"
    r"|remote\..+\.(promisor|partialclonefilter))$",
    re.IGNORECASE,
)
#: Files that make the serving git read objects, history or a git directory from somewhere else.
ELSEWHERE: Final = (
    "objects/info/alternates",
    "objects/info/http-alternates",
    "info/grafts",
    "shallow",
    "commondir",
    "gitdir",
)
PROMISOR_SUFFIX: Final = ".promisor"


def promisor_packs(git_dir: Path) -> list[str]:
    packs = git_dir / "objects" / "pack"
    names = [entry.name for entry in packs.iterdir()] if packs.is_dir() else []
    return sorted(f"objects/pack/{name}" for name in names if name.endswith(PROMISOR_SUFFIX))


@dataclass(frozen=True, slots=True)
class Source:
    """A checkout's common git directory, resolved, and where a fill may read one from."""

    common: Path
    copies: Path

    @classmethod
    def of(cls, real: str, checkout: Path, env: Mapping[str, str], copies: Path) -> "Source | str":
        """The source, or why *checkout* names none: a relative path, no repository, or one that cannot be resolved."""
        if not checkout.is_absolute():
            return f"{checkout} is not an absolute path"
        directories = git_directories(real, ["-C", str(checkout)], env)
        if directories is None:
            return f"{checkout} is not a git checkout"
        try:
            common = directories[1].resolve(strict=True)
        except (OSError, RuntimeError):
            return f"the git directory of {checkout} cannot be resolved"
        return cls(common, copies)

    def _place_refusal(self) -> str:
        try:
            moved = self.common.resolve(strict=True) != self.common
        except (OSError, RuntimeError):
            moved = True
        if moved:
            return f"{self.common} no longer resolves to itself"
        if keying.within(self.common, self.copies) or keying.within(self.copies, self.common):
            return f"{self.common} overlaps the repository copies at {self.copies}"
        if in_control_plane():
            writable = keying.checkouts_root().resolve()
            if not keying.within(self.common, writable):
                return f"{self.common} is not under {writable}, where the checkouts are"
        return Quarantine.holds(self.common) or ""

    def _content_refusal(self, entries: Sequence[tuple[str, str]]) -> str:
        if elsewhere := [name for name in ELSEWHERE if os.path.lexists(self.common / name)]:
            return f"{self.common} reads from elsewhere through {', '.join(elsewhere)}"
        if promisors := promisor_packs(self.common):
            return f"{self.common} fetches missing objects on demand ({', '.join(promisors)})"
        if served := sorted({name for name, _value in entries if SERVED_KEYS.match(name)}):
            return f"{self.common} sets {', '.join(served)}, which the git serving the fill would honour"
        return (refusal(entries) or "") if in_control_plane() else ""

    def refusal(self, real: str, env: Mapping[str, str]) -> str:
        """Why no fill may be served from here now, or ``""``."""
        if reason := self._place_refusal():
            return reason
        try:
            entries = repository_entries(real, ["--git-dir", str(self.common)], env)
        except GuardRefusalError as exc:
            return str(exc)
        return self._content_refusal(entries)
