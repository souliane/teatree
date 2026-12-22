import re

# GitLab deletes every carriage return before it looks for a command, so a CR before the slash does not hide it.
_LINE_START_SLASH = re.compile(r"^(\r*(?: \r*){0,3})/")
# GitLab matches `^/`, so only a slash at column 0 can run: the one thing an indented fence cannot be trusted to hide.
_COLUMN_ZERO_SLASH = re.compile(r"^(\r*)/")
_FENCE_LINE = re.compile(r"^(?P<indent> {0,3})(?P<fence>`{3,}|~{3,})(?P<info>.*)$")


def _opens(line: str) -> re.Match[str] | None:
    match = _FENCE_LINE.match(line)
    return None if match is None or (match["fence"][0] == "`" and "`" in match["info"]) else match


def _closes(opener: str, line: str) -> bool:
    match = _FENCE_LINE.match(line)
    return (
        match is not None
        and match["fence"][0] == opener[0]
        and len(match["fence"]) >= len(opener)
        and not match["info"].strip(" \t")
    )


# A fence indented under a list item ends with the item, so a column-0 line inside it is a paragraph to GitLab.
def _fenced_lines(lines: list[str]) -> dict[int, re.Pattern[str] | None]:
    fenced: dict[int, re.Pattern[str] | None] = {}
    start = 0
    while start < len(lines):
        opening = _opens(lines[start])
        end = (
            None
            if opening is None
            else next((n for n in range(start + 1, len(lines)) if _closes(opening["fence"], lines[n])), None)
        )
        if opening is None or end is None:
            start += 1
            continue
        fenced.update(dict.fromkeys(range(start, end + 1), _COLUMN_ZERO_SLASH if opening["indent"] else None))
        start = end + 1
    return fenced


def neutralize_quick_actions(text: str) -> str:
    lines = text.split("\n")
    fenced = _fenced_lines([line.replace("\r", "") for line in lines])
    return "\n".join(
        pattern.sub(r"\1\\/", line) if (pattern := fenced.get(n, _LINE_START_SLASH)) else line
        for n, line in enumerate(lines)
    )
