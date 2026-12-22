"""Classify a ``Ticket.issue_url``: real forge URL, local anchor, or synthetic sentinel.

Four shapes reach this field, and ``derive_issue_number`` renders all of them as
a forge-looking number, so they are indistinguishable downstream once rendered:

- a real ``http(s)://…`` issue/PR URL — deliverable work on a forge;
- a local anchor (``""``, ``auto:<branch>``) — deliverable work with no forge
    issue behind it;
- a synthetic loop-cadence anchor (``<scheme>://<key>``, the schemes listed in
    :class:`LoopAnchorScheme`) — a recurring schedule that permanently sits at
    ``not_started`` and has no terminal state to reach;
- malformed debris (a bare ``"3274"``) written before ``canonicalize_issue_ref``
    guarded the intake seam; the correctly-formed row for the same issue exists
    separately.

The last two are not deliverable work. Conflating them with the first two would
report cadence anchors and bare-number debris as frozen work.

The loops' own rows are those two plus every row on the synthetic-loop umbrella
(``…/issues/1#directive=``, ``#owner-ask=``, ``#slack=``). The ONE answer to "is
this a loop row", "does the board hide it" and "what does it read as" lives here:
:func:`is_loop_row_url`, :func:`is_loop_anchor_url` / :func:`loop_anchor_q` and
:func:`loop_anchor_description`.

An anchor is what it IS, never what it is not: a registered :class:`LoopAnchorScheme`, a bare number, or an
umbrella row other than a directive's implementation ticket. Every other loop-made row carries work and stays listed.
"""

from enum import StrEnum

from django.db import models

from teatree.utils.url_slug import (
    DIRECTIVE_IMPL_ANCHOR_PREFIX,
    SYNTHETIC_LOOP_UMBRELLA_URL,
    is_conversation_anchor,
    is_synthetic_loop_umbrella_url,
)

#: The kind of the loop row an unfiled owner message was filed on: its anchor fragment reads ``owner-message=<pk>``.
MESSAGE_ROW_KIND = "owner-message"
_HTTP_SCHEMES = ("http://", "https://")
_SCHEME_SEPARATOR = "://"
_DESCRIPTION_PREFIX = "Loop anchor: "
TICKET_DESCRIPTION_LIMIT = 80
PLACEHOLDER_ROW_PREFIX = "auto:"


class LoopAnchorScheme(StrEnum):
    """The schemes of the cadence rows the loops keep as their own schedule key; every producer builds its URL here."""

    ARCHITECTURAL_REVIEW = "architectural-review"
    BACKLOG_SWEEP = "backlog-sweep"
    DOGFOOD_SMOKE = "dogfood-smoke"
    EVAL_LOCAL = "eval-local"
    SCANNING_NEWS = "scanning-news"
    STATUS_PAGE = "status-page"
    TRIAGE_ASSESSOR = "triage-assessor"
    WEEKLY_POST = "weekly-post"

    def url(self, key: str) -> str:
        return f"{self.value}{_SCHEME_SEPARATOR}{key}"


_ANCHOR_PREFIXES = tuple(scheme.url("") for scheme in LoopAnchorScheme)


def _is_bare_number(issue_url: str) -> bool:
    return issue_url.isascii() and issue_url.isdigit()


def directive_impl_anchor(directive_pk: int) -> str:
    """The synthetic ``issue_url`` of the ticket that implements directive *directive_pk*."""
    return f"{DIRECTIVE_IMPL_ANCHOR_PREFIX}{directive_pk}"


class PlaceholderRow:
    """The ``issue_url`` of the placeholder row of a checkout on a branch that no issue is recorded for."""

    @staticmethod
    def url(branch: str) -> str:
        return f"{PLACEHOLDER_ROW_PREFIX}{branch}"

    @staticmethod
    def holds(issue_url: str) -> bool:
        return issue_url.startswith(PLACEHOLDER_ROW_PREFIX)


def is_forge_url(issue_url: str) -> bool:
    """Whether *issue_url* is a real ``http(s)`` forge URL."""
    return issue_url.startswith(_HTTP_SCHEMES)


def is_synthetic_ticket_url(issue_url: str) -> bool:
    """Whether *issue_url* names no deliverable work at all.

    True for a loop-cadence anchor (a non-``http(s)`` ``<scheme>://<overlay>``
    key) and for bare-number debris. False for a real forge URL AND for a local
    anchor (``""`` / ``auto:<branch>``), which is ordinary work carrying no forge
    issue — excluding those would trade a false positive for a false negative.
    """
    if is_forge_url(issue_url):
        return False
    return _SCHEME_SEPARATOR in issue_url or _is_bare_number(issue_url)


def is_loop_row_url(issue_url: str, *, own_turns: bool = False) -> bool:
    """Whether the loops made this row themselves, as opposed to a person's work or an intaken forge issue.

    With *own_turns*, a directive's implementation ticket is left out: it is deliverable work, so its attempts
    count against the cap, while a loop's own turns only measure the row's age.
    """
    if own_turns and issue_url.startswith(DIRECTIVE_IMPL_ANCHOR_PREFIX):
        return False
    return is_synthetic_ticket_url(issue_url) or is_synthetic_loop_umbrella_url(issue_url)


def umbrella_row(issue_url: str) -> tuple[str, str]:
    """``(kind, key)`` of a loop row on the umbrella (its fragment ``<kind>=<key>``), else ``("", "")``."""
    if not is_synthetic_loop_umbrella_url(issue_url):
        return "", ""
    kind, _, key = issue_url.partition("#")[2].partition("=")
    return kind, key


def is_cadence_anchor_url(issue_url: str) -> bool:
    """Whether this row is a registered loop's schedule row, which takes only that loop's own phase."""
    return issue_url.startswith(_ANCHOR_PREFIXES)


def is_loop_anchor_url(issue_url: str) -> bool:
    """Whether this row is a loop anchor with no work of its own, so a board of tickets does not list it."""
    if is_cadence_anchor_url(issue_url) or _is_bare_number(issue_url):
        return True
    return is_synthetic_loop_umbrella_url(issue_url) and not issue_url.startswith(DIRECTIVE_IMPL_ANCHOR_PREFIX)


def synthetic_loop_umbrella_q(field: str) -> models.Q:
    """The ORM twin of :func:`teatree.utils.url_slug.is_synthetic_loop_umbrella_url` over the column *field*."""
    return models.Q(**{field: SYNTHETIC_LOOP_UMBRELLA_URL}) | models.Q(
        **{f"{field}__startswith": f"{SYNTHETIC_LOOP_UMBRELLA_URL}#"}
    )


def loop_anchor_q(field: str) -> models.Q:
    """The ORM twin of :func:`is_loop_anchor_url` over the column *field*."""
    anchor = models.Q(**{f"{field}__regex": r"^[0-9]+$"})
    for prefix in _ANCHOR_PREFIXES:
        anchor |= models.Q(**{f"{field}__startswith": prefix})
    umbrella = synthetic_loop_umbrella_q(field) & ~models.Q(**{f"{field}__startswith": DIRECTIVE_IMPL_ANCHOR_PREFIX})
    return anchor | umbrella


def loop_anchor_description(issue_url: str) -> str:
    """What a loop row reads as when nobody wrote it a description; ``""`` for any other row."""
    if not is_loop_row_url(issue_url):
        return ""
    return f"{_DESCRIPTION_PREFIX}{_row_words(issue_url)}"[:TICKET_DESCRIPTION_LIMIT]


def _row_words(issue_url: str) -> str:
    if is_synthetic_loop_umbrella_url(issue_url):
        return _umbrella_row_words(issue_url)
    scheme, separator, key = issue_url.partition(_SCHEME_SEPARATOR)
    if not separator:
        return "stray ticket number"
    return f"{scheme.replace('-', ' ')} ({key})"


def _umbrella_row_words(issue_url: str) -> str:
    if is_conversation_anchor(issue_url):
        return "conversation"
    kind, value = umbrella_row(issue_url)
    return f"{kind.replace('-', ' ')} {value}".strip() or "umbrella"
