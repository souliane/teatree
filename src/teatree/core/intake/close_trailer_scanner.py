"""Pre-publish scanner that strips ``Closes/Fixes/Resolves`` trailers.

The overlay's ``close_trailer_banned_namespaces`` lists fnmatch
patterns over ``namespace/repo``. When the target PR/MR's repo matches one of
the patterns and the body carries an auto-close trailer, the trailer line is
silently stripped before publishing.

Distinct from the overlay-scoped ``forbid_close_keywords`` gate
which raises ``SystemExit`` to refuse the publish: this scanner cleans
the body and lets the publish proceed.

An overlay declaring no namespaces is a no-op.
"""

import re

from teatree.utils.close_keywords import CLOSE_KEYWORDS, namespace_is_banned

CLOSE_TRAILER_RE = re.compile(
    rf"^(?P<kw>{CLOSE_KEYWORDS})(?P<part>\s+part\s+of)?"
    r"(?::\s*|\s+)"
    r"(?P<ref>(?:[\w./-]+)?#\d+|https?://\S+)",
    re.IGNORECASE | re.MULTILINE,
)


def strip_close_trailers(body: str) -> str:
    """Remove every line that starts with a ``Closes|Fixes|Resolves`` trailer.

    Case-insensitive. Matches the ``part of`` variant and both ``#N`` and
    full-URL reference forms. Trailing blank lines exposed by the removal
    are also stripped so the cleaned body has no dangling whitespace.
    """
    if not body:
        return body
    cleaned_lines = [line for line in body.splitlines() if not CLOSE_TRAILER_RE.match(line)]
    cleaned = "\n".join(cleaned_lines)
    return cleaned.rstrip()


def apply_publish_gate(body: str, *, repo: str, patterns: list[str]) -> str:
    """Strip close trailers when *repo* matches a banned namespace pattern.

    *repo* is the repository IDENTITY (an ``namespace/repo`` slug or its web URL), never
    a local checkout path — a path never matches a namespace pattern, so it would pass
    every banned repo.

    Returns the cleaned body, or *body* unchanged when the namespace is not
    banned. No configured *patterns* is the documented no-op default and always
    returns *body*; with patterns configured, an UNIDENTIFIABLE repo (empty
    *repo*) fails CLOSED — a gate that cannot name the destination cannot clear
    it. Idempotent — running the scanner over an already-clean body returns the
    same body.
    """
    if not patterns:
        return body
    if repo and not namespace_is_banned(repo, patterns):
        return body
    return strip_close_trailers(body)
