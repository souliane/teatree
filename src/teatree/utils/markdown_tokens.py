"""Markdown read as tokens, with the parser loaded on the first read rather than when ``t3`` starts."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from markdown_it.token import Token


def markdown_tokens(text: str) -> "list[Token]":
    from markdown_it import MarkdownIt

    return MarkdownIt().parse(text)
