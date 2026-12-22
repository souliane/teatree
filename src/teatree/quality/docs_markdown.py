import html
import re
from collections import Counter
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import TypedDict

from markdown import Markdown

_GITHUB_EXTENSIONS = ("toc", "tables", "fenced_code")
_DOCS_PAGE_EXTENSIONS = (*_GITHUB_EXTENSIONS, "attr_list", "md_in_html")


class AnchorParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.ids: Counter[str] = Counter()
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.ids.update(
            value for name, value in attrs if value is not None and (name == "id" or (tag == "a" and name == "name"))
        )
        self.links.extend(
            value
            for name, value in attrs
            if value is not None and ((tag == "a" and name == "href") or (tag == "img" and name == "src"))
        )


class TocEntry(TypedDict):
    id: str
    name: str
    children: list["TocEntry"]


class TocMarkdown(Markdown):
    toc_tokens: list[TocEntry]


def _toc_entries(tokens: list[TocEntry]) -> list[tuple[str, str]]:
    entries = []
    for token in tokens:
        entries.append((str(token["id"]), str(token["name"])))
        entries.extend(_toc_entries(token["children"]))
    return entries


@dataclass(frozen=True)
class MarkdownDocument:
    anchors: frozenset[str]
    links: tuple[str, ...]


def render_document(text: str, *, github: bool = False) -> MarkdownDocument:
    renderer = TocMarkdown(extensions=list(_GITHUB_EXTENSIONS if github else _DOCS_PAGE_EXTENSIONS))
    rendered = renderer.convert(text)
    parser = AnchorParser()
    parser.feed(rendered)
    if not github:
        return MarkdownDocument(frozenset(parser.ids), tuple(parser.links))
    entries = _toc_entries(renderer.toc_tokens)
    parser.ids.subtract(anchor for anchor, _ in entries)
    anchors = {anchor for anchor, count in parser.ids.items() if count > 0}
    used: set[str] = set()
    for _original, title in entries:
        slug = re.sub(r"[^\w -]", "", html.unescape(title)).lower().replace(" ", "-")
        candidate, count = slug, 0
        while candidate in used:
            count += 1
            candidate = f"{slug}-{count}"
        used.add(candidate)
        anchors.add(candidate)
    return MarkdownDocument(frozenset(anchors), tuple(parser.links))


def headings(text: str, *, github: bool = False) -> frozenset[str]:
    return render_document(text, github=github).anchors
