"""An answer is repaired of the shorthand a card is refused for."""

import re

from teatree.core.modelkit.question_card import LABELLED_LINK, URL, internal_shorthand

_LINKS = re.compile(f"{LABELLED_LINK.pattern}|{URL.pattern}")


def without_internal_shorthand(text: str) -> str:
    """*text* with each internal shorthand token dropped outside its links: an answer is repaired, a card refused."""
    tokens = tuple(dict.fromkeys(internal_shorthand(text)))
    if not tokens:
        return text
    pieces: list[str] = []
    end = 0
    for link in _LINKS.finditer(text):
        pieces += [_without(text[end : link.start()], tokens), link.group(0)]
        end = link.end()
    return "".join([*pieces, _without(text[end:], tokens)])


def _without(segment: str, tokens: tuple[str, ...]) -> str:
    for token in tokens:
        segment = segment.replace(f" {token}", "").replace(token, "")
    return segment
