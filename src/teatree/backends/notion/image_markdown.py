"""Markdown image references that can be published as durable Notion external images."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from urllib.parse import urlsplit

from teatree.backends.notion.errors import NotionUnsupportedMarkdownError

_IMAGE_START = re.compile(r"\\.|(?P<ticks>`+).*?(?P=ticks)|!\[")
_CAPTION = re.compile(r"((?:\\.|[^\\\[\]]|\[[^\[\]]*\])*)\]\(")
_DELIMITER = re.compile(r"\\.|[()\s]")
_ESCAPE = re.compile(r"\\([\\\[\]()])")


def _destination_end(text: str, start: int) -> int | None:
    if text.startswith("<", start):
        end = text.find(">)", start + 1)
        return end + 1 if end >= 0 else None
    depth = 1
    for delimiter in _DELIMITER.finditer(text, start):
        character = delimiter[0]
        if character.isspace():
            break
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth == 0:
                return delimiter.start()
    return None


@dataclass(frozen=True, slots=True)
class ImageReference:
    caption: str
    url: str

    @property
    def markdown(self) -> str:
        caption = re.sub(r"([\\\[\]])", r"\\\1", self.caption)
        target = f"<{self.url}>" if "(" in self.url or ")" in self.url else self.url
        return f"![{caption}]({target})"


def external_url(value: object) -> str | None:
    if not isinstance(value, str) or re.search(r"[\s<>\\]", value):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme == "https" and parts.hostname:
            return value
    except ValueError:
        pass
    return None


def image_references(text: str) -> Iterator[tuple[int, int, ImageReference]]:
    if "![" not in text:
        return
    position = 0
    while match := _IMAGE_START.search(text, position):
        position = match.end()
        if match[0] != "![":
            continue
        label = _CAPTION.match(text, position)
        end = _destination_end(text, label.end()) if label else None
        if label is None or end is None:
            msg = (
                f"Unsupported Markdown image {text[match.start() :]!r}. Use ![caption](https://…) or a raw image block."
            )
            raise NotionUnsupportedMarkdownError(msg)
        source = text[label.end() : end]
        url = external_url(_ESCAPE.sub(r"\1", source[1:-1] if source.startswith("<") else source))
        if url is None:
            msg = f"Image source {source!r} needs a public HTTPS URL or an uploaded Notion file."
            raise NotionUnsupportedMarkdownError(msg)
        position = end + 1
        yield match.start(), position, ImageReference(_ESCAPE.sub(r"\1", label[1]), url)
