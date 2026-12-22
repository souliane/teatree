"""A review note's summary bullet: written and read back by one encoding."""

import re

from teatree.core.modelkit.finding_anchor import finding_anchor

_FILE_PREFIX = re.compile(r"^`(?P<file>[^`]*?)(?::\d+)?`:\s*")
#: A file already ending in `:<digits>` always gets its line written, so it never reads as another file's line.
_LINE_LIKE = re.compile(r":\d+$")
_BULLET = re.compile(r"^(?P<indent>[ \t]*)-[ \t]+")
_ESCAPE = "\\"
_CONTINUATION = "  "


def summary_bullet(file: str, said: str, *, line: int = 0) -> str:
    """A file's point behind `` `file:line`: ``; a fileless point that could read as one opens with a backslash."""
    point = said.lstrip()
    first, *rest = point.split("\n")
    text = "\n".join([first, *(f"{_CONTINUATION}{line}" if line.strip() else "" for line in rest)])
    if file:
        anchor = f"{file}:0" if line <= 0 and _LINE_LIKE.search(file) else finding_anchor(file, line)
        return f"- `{anchor}`: {text}"
    return f"- {_ESCAPE}{text}" if point.startswith(_ESCAPE) or _FILE_PREFIX.match(point) else f"- {text}"


def read_bullet(bullet: str) -> tuple[str, str]:
    """The (file, text) :func:`summary_bullet` encodes."""
    if bullet.startswith(_ESCAPE):
        return "", bullet.removeprefix(_ESCAPE)
    prefix = _FILE_PREFIX.match(bullet)
    return (prefix["file"], bullet[prefix.end() :]) if prefix else ("", bullet)


def listed_bullets(body: str) -> tuple[tuple[str, str], ...]:
    """*body*'s bullets as (file, text): the first bullet's indent is the list's, and a deeper line continues one."""
    bullets: list[list[str]] = []
    indent: int | None = None
    for line in body.splitlines():
        depth = len(line) - len(line.lstrip())
        if bullets and indent is not None and (not line.strip() or depth > indent):
            bullets[-1].append(line[min(depth, indent + len(_CONTINUATION)) :])
        elif bullet := _BULLET.match(line):
            indent = len(bullet["indent"])
            bullets.append([line[bullet.end() :]])
        else:
            indent = None
    return tuple(read_bullet("\n".join(lines).rstrip()) for lines in bullets)
