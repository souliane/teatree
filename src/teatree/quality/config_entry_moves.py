"""The ``per-file-ignores`` and coverage ``omit`` entries a config line names, and whether a diff only moved them."""

import posixpath
import re
from collections import Counter
from dataclasses import dataclass
from typing import Final

_QUOTED_ENTRY_RE: Final[re.Pattern[str]] = re.compile(r"""["']([^"']+)["']""")
_IGNORE_ENTRY_RE: Final[re.Pattern[str]] = re.compile(r"""["']([^"']+)["']\s*=\s*\[([^\]]*)""")


@dataclass(frozen=True)
class Entry:
    kind: str
    glob: str
    codes: frozenset[str]


def entries(line: str) -> list[Entry]:
    """The entries a ``per-file-ignores`` or coverage ``omit`` config line names."""
    stripped = line.strip()
    if not stripped or stripped[0] == "#":
        return []
    if "per-file-ignores" in stripped:
        return [
            Entry("ignore", glob, frozenset(_QUOTED_ENTRY_RE.findall(codes)))
            for glob, codes in _IGNORE_ENTRY_RE.findall(stripped)
        ]
    if re.match(r"omit\s*=", stripped):
        return [Entry("omit", glob, frozenset()) for glob in _QUOTED_ENTRY_RE.findall(stripped)]
    return []


def moved(stripped: str, config_path: str, removed: Counter[Entry]) -> list[Entry] | None:
    """The removals that cover every entry the added line names, or None when one was not removed elsewhere in the diff.

    Only the path decides that an entry moved; a rule code the removed entry did not carry is a new relaxation.
    Each removal covers one added entry, and the caller subtracts the returned removals from its own count.
    """
    config_dir = posixpath.dirname(config_path)
    available = Counter(removed)
    covering: list[Entry] = []
    for named in entries(stripped):
        path = posixpath.join(config_dir, named.glob)
        candidates = [
            entry
            for entry, count in available.items()
            if count > 0 and (entry.kind, entry.glob) == (named.kind, path) and named.codes <= entry.codes
        ]
        if not candidates:
            return None
        source = min(candidates, key=lambda entry: len(entry.codes))
        available[source] -= 1
        covering.append(source)
    return covering or None
