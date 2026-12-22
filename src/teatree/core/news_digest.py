"""The press-review digest, rendered for Slack.

The digest goes to Slack, where the formatting rule applies: **clickable
links, and code symbols / file paths in monospace.** A digest of inert
``[title](url)`` text and bare ``src/…`` paths satisfies neither.

Links go through :func:`~teatree.slack_mrkdwn.slack_linkify` (the single mrkdwn
rewriter — markdown links become ``<url|label>``, existing spans are preserved so
the transform stays idempotent). Code spans are applied HERE, before linkify, so
the backticked spans are already protected when the link rewriter runs.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from teatree.core.code_tokens import rewrite_code_tokens
from teatree.slack_mrkdwn import normalize_slack_message, slack_linkify

_CODE_SPAN_RE = re.compile(r"`[^`\n]+`")

DIGEST_SIGNAL = "news-digest"


@dataclass(frozen=True, slots=True)
class DigestItem:
    """One candidate the scan surfaced, as it appears in the digest."""

    title: str
    url: str
    rationale: str
    decision: str
    issue_url: str = ""


def format_code_symbols(text: str) -> str:
    """Wrap bare file paths and dotted symbols in backticks, leaving spans and URLs alone.

    Detection is the shared :func:`~teatree.core.code_tokens.rewrite_code_tokens`
    the dashboard also uses — only the wrapping differs, so the two surfaces can
    never disagree about what a code token is.
    """
    return rewrite_code_tokens(text, lambda token: f"`{token}`", protected=(_CODE_SPAN_RE,))


def digest_key(task_pk: int) -> str:
    """One scan's digest key: the registered push signal, then the scan's own task."""
    return f"{DIGEST_SIGNAL}:{task_pk}"


def render_digest(items: Sequence[DigestItem], *, scanned_on: str, sources_read: int) -> str:
    """The Slack-ready press review; a scan with nothing new is one line saying so, so a quiet day is never silent."""
    if not items:
        return f"Press review — {scanned_on} — nothing new in the {sources_read} source(s) read."
    lines = [
        f"Press review — {scanned_on} — {len(items)} article decision(s) recorded.",
        "",
    ]
    for item in items:
        issue = f" [issue]({item.issue_url})" if item.issue_url else ""
        lines.append(f"- [{item.title}]({item.url}) — {item.decision}{issue} — {format_code_symbols(item.rationale)}")
    return slack_linkify(normalize_slack_message("\n".join(lines)))


__all__ = ["DIGEST_SIGNAL", "DigestItem", "digest_key", "format_code_symbols", "render_digest"]
