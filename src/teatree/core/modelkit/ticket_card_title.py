"""How a card names a ticket: its own title, else its merge request's, else the request and its repository."""

import re
from collections.abc import Iterable
from urllib.parse import urlparse

from teatree.core.modelkit.plain_sentence import identifiers_as_words, shown_title
from teatree.core.modelkit.question_card import MAX_CARD_TITLE_CHARS, safe_card_title
from teatree.utils.url_slug import pr_ref_from_url, slug_from_issue_or_pr_url

UNTITLED = "untitled work"
#: The keys of a ticket's ``extra`` a title is read from: a list of many tickets loads these and not the whole of it.
TITLE_KEYS = ("issue_title", "mr_title_generated", "prs")
#: A trailing link or reference, closed or cut off inside the link by a seed at the column limit.
_TRAILING_REFERENCE = re.compile(r"\s*\((?:https?://[^\s()]*\)?|[#!]\d+\))\s*$")


def shown_ticket_title(short_description: object, extra: object, *, url: str = "") -> str:
    """The title :func:`safe_ticket_card_title` picks, else the first one as plain words, for shown titles."""
    titles = _ticket_titles(short_description, extra, url=url)
    return shown_title(identifiers_as_words(_picked(titles, titles[0] if titles else "")))


def _ticket_titles(
    short_description: object, extra: object, *, url: str = "", merge_request_titles: Iterable[str] = ()
) -> tuple[str, ...]:
    """Every title that may name the ticket, best first: its own, then the request at *url*'s, then the others'."""
    recorded = _recorded_titles(extra)
    linked = recorded.pop(url, "")
    generated = extra.get("mr_title_generated") if isinstance(extra, dict) else None
    ordered = (
        *_own_titles(short_description, extra),
        linked,
        *merge_request_titles,
        *recorded.values(),
        generated if isinstance(generated, str) else "",
        _issue_title(extra),
    )
    return tuple(dict.fromkeys(filter(None, map(_bare, ordered))))


def safe_ticket_card_title(
    short_description: object,
    extra: object,
    fallback: str,
    *,
    url: str = "",
    merge_request_titles: Iterable[str] = (),
) -> str:
    """The first of the ticket's titles an owner reads as plain words, else *fallback*."""
    titles = _ticket_titles(short_description, extra, url=url, merge_request_titles=merge_request_titles)
    return _picked(titles, fallback)


def recorded_pr_title(extra: object, url: str) -> str:
    """The title the forge sync recorded for the pull request at *url*, its trailing reference dropped."""
    return _bare(_recorded_titles(extra).get(url, ""))


def neutral_link_label(url: str) -> str:
    """What a link to *url* is labelled when nothing records a readable title: the request and its repository."""
    if (ref := pr_ref_from_url(url)) is not None:
        kind = "merge request" if ref.host_kind == "gitlab" else "pull request"
        return f"{kind} {ref.pr_id} of {ref.slug.rsplit('/', 1)[-1]}"
    if slug := slug_from_issue_or_pr_url(urlparse(url).path):
        return f"an issue of {slug.rsplit('/', 1)[-1]}"
    return UNTITLED


def _picked(titles: tuple[str, ...], fallback: str) -> str:
    return next(filter(None, (safe_card_title(title, "") for title in titles)), fallback)


def _bare(title: str) -> str:
    return _TRAILING_REFERENCE.sub("", " ".join(title.split()))


def _recorded_titles(extra: object) -> dict[str, str]:
    prs = extra.get("prs") if isinstance(extra, dict) else None
    entries = prs.items() if isinstance(prs, dict) else ()
    return {
        str(url): entry["title"]
        for url, entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("title"), str)
    }


def _issue_title(extra: object) -> str:
    legacy = extra.get("issue_title", "") if isinstance(extra, dict) else ""
    return legacy.strip() if isinstance(legacy, str) else ""


def _own_titles(short_description: object, extra: object) -> tuple[str, ...]:
    """The short description, after the issue title it was cut from; a seed cut mid-word ends at its last word."""
    stored = short_description if isinstance(short_description, str) else ""
    short = stored.strip()
    full = _issue_title(extra)
    ellipsis_prefix = short.removesuffix("...").removesuffix("…")
    cut = bool(full and full.startswith(ellipsis_prefix)) and (
        short.endswith(("…", "...")) or (len(stored) >= MAX_CARD_TITLE_CHARS and len(full) > len(short))
    )
    if len(short) == MAX_CARD_TITLE_CHARS and short[-1].isalnum() and short != full:
        short = short.rsplit(" ", 1)[0].rstrip(" ,:;.-")
    return (full, short) if cut else (short,)
