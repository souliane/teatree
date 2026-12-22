import datetime as dt
import re
from dataclasses import dataclass

from teatree.owner_asks.owner_ask_pointer import digest

DEFAULT_YEAR = 2026
MAX_HEADER_CHARACTERS = 60
RESULT_SEPARATOR = " -> "

_BULLET_PREFIX = re.compile(r"[ \t]{0,8}[-*+][ \t]+")
_OWNER = re.compile(r"\bowner\b", re.IGNORECASE)
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}Z")
_DAY_TIME = re.compile(r"(?P<day>\d{1,2}) (?P<month>[A-Za-z]{3}) ~?(?P<time>\d{2}:\d{2})Z,?")
_QUOTED_LEAD = re.compile(r"[^'\"]{0,60}:\s*(?P<mark>['\"])")
_MONTHS = {
    name: number
    for number, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1
    )
}


@dataclass(frozen=True, slots=True)
class Entry:
    captured_at: dt.datetime
    quote: str
    request: str

    @property
    def durable_key(self) -> str:
        return f"import:md:{digest(f'{self.captured_at.isoformat()} {self.request}')}"


def _instant(header: str) -> dt.datetime | None:
    if _ISO.fullmatch(header):
        return dt.datetime.fromisoformat(header)
    if (match := _DAY_TIME.fullmatch(header)) is None:
        return None
    return dt.datetime(
        DEFAULT_YEAR,
        _MONTHS[match["month"].lower()],
        int(match["day"]),
        int(match["time"][:2]),
        int(match["time"][3:]),
        tzinfo=dt.UTC,
    )


def parse_line(line: str) -> Entry | None:
    prefix = _BULLET_PREFIX.match(line)
    if prefix is None:
        return None
    body = line[prefix.end() :]
    found = _OWNER.search(body, 0, MAX_HEADER_CHARACTERS)
    if found is None:
        return None
    tail = body[found.end() :]
    try:
        at = _instant(body[: found.start()].strip(" \t,("))
    except (ValueError, KeyError):
        return None
    if at is None:
        return None
    head = tail.split(RESULT_SEPARATOR, 1)[0]
    return Entry(at, _quote(head) or head.strip(" :-"), head.strip())


def _quote(text: str) -> str:
    lead = _QUOTED_LEAD.match(text)
    if lead is None:
        return ""
    mark, position = lead["mark"], lead.end()
    while (closing := text.find(mark, position)) != -1:
        if _closes(text, closing):
            return text[lead.end() : closing].strip()
        position = closing + 1
    return ""


def _closes(text: str, at: int) -> bool:
    if text[at + 1 : at + 2].isalnum():
        return False
    plural_possessive = text[at - 1 : at] == "s" and text[at + 1 : at + 2] == " " and text[at + 2 : at + 3].isalpha()
    return not plural_possessive


def names_owner(line: str) -> bool:
    prefix = _BULLET_PREFIX.match(line)
    return prefix is not None and _OWNER.search(line[prefix.end() :], 0, MAX_HEADER_CHARACTERS) is not None
