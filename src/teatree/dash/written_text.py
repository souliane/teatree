"""Text written for a chat (Slack's dialect or Markdown), as safe HTML: code, links, bold, lists and line breaks."""

import re
from collections.abc import Callable

from django.utils.html import escape, format_html, format_html_join
from django.utils.safestring import SafeString, mark_safe

from teatree.core.modelkit.question_card import LABELLED_LINK, URL

_FENCE = re.compile(r"```[^\S\n]*(?:\w+\n|\n)?(.*?)\n?```", re.DOTALL)
_ITEM = re.compile(r"^\s*[-*\u2022]\s+(.*)$")
_CODE = re.compile(r"`([^`\n]+)`")
_MARKDOWN_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")
_BOLD = re.compile(r"\*{1,2}(?=\S)([^*\n]+?)(?<=\S)\*{1,2}")
_TRAILING = ".,;:!?)"
_ENTITIES = (("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&"))


def written_text(text: str) -> SafeString:
    """*text* as HTML. Every character that is not one of its own marks is escaped."""
    parts: list[SafeString] = []
    end = 0
    for fence in _FENCE.finditer(text):
        parts += [*_blocks(text[end : fence.start()]), format_html("<pre><code>{}</code></pre>", fence[1])]
        end = fence.end()
    return mark_safe("".join([*parts, *_blocks(text[end:])]))  # noqa: S308 - every part is escaped or built by format_html


def _blocks(text: str) -> list[SafeString]:
    """The paragraphs and lists of *text*, which holds no fenced code."""
    blocks: list[SafeString] = []
    lines: list[str] = []
    items: list[str] = []

    def close() -> None:
        if lines:
            blocks.append(
                format_html("<p>{}</p>", format_html_join(mark_safe("<br>"), "{}", ((_Line.html(x),) for x in lines)))
            )
        if items:
            blocks.append(
                format_html("<ul>{}</ul>", format_html_join("", "<li>{}</li>", ((_Line.html(x),) for x in items)))
            )
        lines.clear()
        items.clear()

    for line in text.splitlines():
        item = _ITEM.match(line)
        if (item and lines) or (not item and items) or not line.strip():
            close()
        if item:
            items.append(item[1])
        elif line.strip():
            lines.append(line.strip())
    close()
    return blocks


class _Line:
    """One line's marks, each looked for in what the one before left: code, links, then bold words."""

    @classmethod
    def html(cls, line: str) -> SafeString:
        return _split(line, _CODE, lambda code: format_html("<code>{}</code>", code[1]), cls._labelled)

    @classmethod
    def _labelled(cls, text: str) -> SafeString:
        return _split(
            text, LABELLED_LINK, lambda link: _link(link[0][1:].partition("|")[0], _plain(link[1])), cls._markdown
        )

    @classmethod
    def _markdown(cls, text: str) -> SafeString:
        return _split(text, _MARKDOWN_LINK, lambda link: _link(link[2], link[1]), cls._bare)

    @classmethod
    def _bare(cls, text: str) -> SafeString:
        def shown(link: re.Match[str]) -> SafeString:
            url = link[0].strip("<>")
            address = url.rstrip(_TRAILING)
            return format_html("{}{}", _link(address, address), url[len(address) :])

        return _split(text, URL, shown, cls._bold)

    @staticmethod
    def _bold(text: str) -> SafeString:
        return _split(
            text,
            _BOLD,
            lambda bold: format_html("<strong>{}</strong>", _plain(bold[1])),
            lambda rest: escape(_plain(rest)),
        )


def _split(
    text: str, mark: re.Pattern[str], shown: Callable[[re.Match[str]], SafeString], rest: Callable[[str], SafeString]
) -> SafeString:
    parts: list[SafeString] = []
    end = 0
    for match in mark.finditer(text):
        parts += [rest(text[end : match.start()]), shown(match)]
        end = match.end()
    return mark_safe("".join([*parts, rest(text[end:])]))  # noqa: S308 - both callables return safe HTML


def _link(url: str, label: str) -> SafeString:
    return format_html('<a href="{}" target="_blank" rel="noopener">{}</a>', _plain(url), label)


def _plain(text: str) -> str:
    """*text* with the three characters Slack writes as entities read back."""
    for entity, character in _ENTITIES:
        text = text.replace(entity, character)
    return text


__all__ = ["written_text"]
