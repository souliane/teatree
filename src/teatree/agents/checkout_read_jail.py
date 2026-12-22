"""A phase whose run may read files only inside its ticket's checkout, and none at all when the ticket has none.

The check before asking gets its facts in the brief; the checkout is the one place it may read beyond them. A
runtime that takes hooks has every read refused unless each input naming a path stays inside the checkout, as the
tool will read it: ``~`` refused, links resolved, every key known. A tool that walks a directory is refused while a
link under that directory leads outside the checkout, since the walk may follow it. A runtime without hooks cannot
be refused input by input, so it gets no file-reading tool at all.
"""

import os
from collections.abc import Mapping
from pathlib import Path, PurePosixPath

from teatree.core.modelkit.phases import TICKET_ASSESSING_PHASE

JAILED_PHASES = frozenset({TICKET_ASSESSING_PHASE})
READ_TOOLS = ("Read", "Grep", "Glob", "LS", "NotebookRead")
#: Per tool, the keys naming a path the tool opens; ``None`` names the checkout itself when the key is left out.
_PATHS: Mapping[str, tuple[str, ...]] = {
    "Read": ("file_path",),
    "Grep": ("path",),
    "Glob": ("path",),
    "LS": ("path",),
    "NotebookRead": ("notebook_path",),
}
#: Per tool, the keys holding a file pattern matched under the path: relative, with no ``..`` segment.
_PATTERNS: Mapping[str, tuple[str, ...]] = {"Grep": ("glob",), "Glob": ("pattern",), "LS": ("ignore",)}
#: Per tool, the keys that name no file: options, a search expression, a cell.
_OPTIONS: Mapping[str, frozenset[str]] = {
    "Read": frozenset({"offset", "limit", "pages"}),
    "Grep": frozenset(
        {"pattern", "type", "output_mode", "-i", "-n", "-A", "-B", "-C", "context", "head_limit", "offset", "multiline"}
    ),
    "Glob": frozenset(),
    "LS": frozenset(),
    "NotebookRead": frozenset({"cell_id"}),
}
_WALKS = frozenset({"Grep", "Glob", "LS"})


def _pattern_refusal(value: object) -> str:
    values = value if isinstance(value, list) else [value]
    for item in values:
        if not isinstance(item, str):
            return "a pattern that is not text"
        if item.startswith(("~", "\\")) or PurePosixPath(item).is_absolute():
            return f"the pattern {item} is not relative to the checkout"
        if ".." in item.replace("\\", "/").split("/"):
            return f"the pattern {item} climbs out of its folder"
    return ""


class CheckoutReadJail:
    """Refuses a read that could reach outside *root*; with no root every read is refused."""

    def __init__(self, root: str | None) -> None:
        self.root = Path(root).resolve() if root else None
        self._escaping: tuple[Path, ...] | None = None

    def escaping_links(self) -> tuple[Path, ...]:
        """The links under the checkout that lead outside it, found once: the run writes nothing."""
        if self._escaping is None:
            found: list[Path] = []
            for folder, dirs, files in os.walk(self.root or ".", followlinks=False):
                for name in (*dirs, *files):
                    entry = Path(folder) / name
                    if entry.is_symlink() and not self._inside(entry.resolve()):
                        found.append(entry)
            self._escaping = tuple(found)
        return self._escaping

    def _inside(self, target: Path) -> bool:
        return self.root is not None and target.is_relative_to(self.root)

    def _path_refusal(self, root: Path, value: object) -> tuple[str, Path | None]:
        if not isinstance(value, str) or not value or value.startswith("~"):
            return f"the path {value!r} is not a plain path in the checkout", None
        target = (Path(value) if Path(value).is_absolute() else root / value).resolve()
        if not self._inside(target):
            return f"{value} is outside the ticket's checkout", None
        return "", target

    def refusal(self, tool: str, tool_input: Mapping[str, object]) -> str:
        """Why *tool* may not read with *tool_input*, or ``""`` when every path it names stays in the checkout."""
        if (root := self.root) is None:
            return "this ticket has no checkout"
        known = {*_PATHS[tool], *_PATTERNS.get(tool, ()), *_OPTIONS[tool]}
        if unknown := sorted(set(tool_input) - known):
            return f"the input names {', '.join(unknown)}, which this check cannot vouch for"
        searched = root
        for key in _PATHS[tool]:
            if key in tool_input:
                why, target = self._path_refusal(root, tool_input[key])
                if why:
                    return why
                searched = target or searched
        for key in _PATTERNS.get(tool, ()):
            if key in tool_input and (why := _pattern_refusal(tool_input[key])):
                return why
        if tool in _WALKS and any(link.is_relative_to(searched) for link in self.escaping_links()):
            return "a link under that folder leads outside the ticket's checkout"
        return ""


__all__ = ["JAILED_PHASES", "READ_TOOLS", "CheckoutReadJail"]
