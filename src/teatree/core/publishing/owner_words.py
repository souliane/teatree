"""The owner's recorded words, which no text the factory writes to a repository may reproduce.

The session hook only sees what the owner typed in that session. Their words also
reach a run relayed from Slack or quoted in a brief, so every server-side writer
checks the words the factory recorded: the quote of every owner grant and
what each overlay's own store keeps (the default overlay's owner-ask messages).
A store that cannot be read raises, so the write it guards does not
happen.
"""

from collections.abc import Collection

from teatree.core.overlay_loader import get_all_overlays
from teatree.hooks import verbatim_paste


def recorded_owner_words() -> list[str | frozenset[str]]:
    from teatree.core.models.owner_grant import OwnerGrant

    words: list[str | frozenset[str]] = list(OwnerGrant.objects.values_list("quote", flat=True))
    for overlay in get_all_overlays().values():
        words.extend(overlay.owner_words())
    return words


def owner_words_verdict(
    text: str, owner_words: Collection[str | frozenset[str]] | None = None
) -> verbatim_paste.Verdict:
    """Whether *text* reproduces the owner's words: *owner_words* when given, else the recorded ones."""
    said = recorded_owner_words() if owner_words is None else list(owner_words)
    return verbatim_paste.scan_body(text, operator_messages=said)


def paraphrase_instruction(verdict: verbatim_paste.Verdict) -> str:
    """The refusal detail; it never repeats the reproduced words, since a refusal can itself be posted somewhere."""
    return (
        f"{verdict.words} consecutive words reproduce the owner's own words. Write the text in your own words: "
        "the owner's words go in briefs to agents, never onto an issue, a merge request, a note or a commit."
    )
