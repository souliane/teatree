"""Find bookkeeping references in new source comments using the shared diff iterator."""

import re
from collections.abc import Iterable

from teatree.hooks._diff_lines import SLASH_COMMENT_SUFFIXES, DiffKind, DiffLine, is_doc_path, iter_diff_lines
from teatree.hooks.privacy_generic_detectors import PRIVACY_MARKER

CATEGORY = "code_comment_self_reference"

# Self-referential bookkeeping patterns. Each is an unambiguous reference
# to an MR/PR, a ticket/workstream-number, or process narration — never a
# plain architecture term. Matched case-insensitively against the COMMENT
# portion of an added line only.
_SELF_REF_PATTERNS: tuple[re.Pattern[str], ...] = (
    # MR/PR references.
    re.compile(r"!\d{3,4}\b"),
    re.compile(r"\bMR\s+!"),
    re.compile(r"\bmerge request\b", re.IGNORECASE),
    re.compile(r"\bPR\s+#\d"),
    # Only the BOOKKEEPING form (a tracker reference follows), never the bare verb  # privacy-scan:allow
    # or noun, which is this codebase's own domain vocabulary — the dream loop folds  # privacy-scan:allow
    # a transcript corpus into memories, so matching the bare stem flagged ordinary  # privacy-scan:allow
    # architecture comments. Same line the `workstream` / `umbrella` exclusions draw:
    # the tracker REFERENCE is what makes it a self-reference, not the word.
    re.compile(r"\bconsolidat\w*\s+(?:in|into|under)\s+\S*[!#]\d", re.IGNORECASE),
    re.compile(r"\bthis MR\b", re.IGNORECASE),
    re.compile(r"\bsee MR\b", re.IGNORECASE),
    re.compile(r"\bsuperseded by\b", re.IGNORECASE),
    # Ticket / workstream-number references. A JIRA-style tracker key —
    # 2+ uppercase letters, a hyphen, 2+ digits — is the generic shape of
    # a ticket id left in a comment. Well-known standard/crypto prefixes
    # (SHA-256, RFC-3339, ISO-8601, …) share the shape but are not
    # bookkeeping; they are excluded in ``_matches_self_ref``.
    re.compile(r"\b[A-Z]{2,}-\d{2,}\b"),
    # ``tracker#12`` and ``acme/shop#12``; a URL fragment is preceded by its host or path.
    re.compile(r"(?<![\w.:/-])(?:[A-Za-z][\w-]*/)*[A-Za-z][\w-]*#\d+\b"),
    re.compile(r"\bworkstream\s+#?\d+\b", re.IGNORECASE),
    re.compile(r"\bsub-ticket\b", re.IGNORECASE),
    # Process narration.
    re.compile(r"\bper the spec\b", re.IGNORECASE),
    re.compile(r"\bper review\b", re.IGNORECASE),
    re.compile(r"\bas requested\b", re.IGNORECASE),
    re.compile(r"\bper pentest\b", re.IGNORECASE),
    re.compile(r"\bpentest\b", re.IGNORECASE),
)

# File suffixes whose languages use ``#`` line comments. Unlike the density
# pass, YAML/TOML count here: a ``#`` comment in config CAN carry a bookkeeping
# self-reference worth flagging.
_HASH_COMMENT_SUFFIXES = (".py", ".sh", ".bash", ".rb", ".yml", ".yaml", ".toml")


def _comment_text(path: str, code: str) -> str | None:
    """Return the comment portion of a code line, or ``None`` if no comment.

    Best-effort, language-aware on the FILE SUFFIX: ``#`` for hash-comment
    languages, ``//`` and ``/* */`` for slash-comment languages. A naive
    first-marker split is intentional — it can over-include a marker that
    sits inside a string literal, but the patterns it feeds only match
    bookkeeping refs, so a string like ``"https://x/-/merge_requests/123"``
    (a bare-number URL, not a bang-MR ref, with no ``# comment``) does not
    trip. The goal is to AVOID scanning code identifiers/data, not to write
    a full parser.
    """
    lowered = path.lower()
    if lowered.endswith(_HASH_COMMENT_SUFFIXES):
        marker = code.find("#")
        return code[marker:] if marker != -1 else None
    if lowered.endswith(SLASH_COMMENT_SUFFIXES):
        line_marker = code.find("//")
        block_open = code.find("/*")
        markers = [m for m in (line_marker, block_open) if m != -1]
        return code[min(markers) :] if markers else None
    return None


# Well-known standard / crypto identifiers that share the JIRA-key shape
# (``<UPPER>-<digits>``) but are not ticket bookkeeping.
_TRACKER_KEY_FALSE_POSITIVES = frozenset(
    {"SHA", "UTF", "ISO", "RFC", "AES", "RSA", "CVE", "UTC", "SOC", "FIPS", "PEP", "GMT", "CRC", "MD"}
)


def _matches_self_ref(comment: str) -> str | None:
    """Return the matched bookkeeping substring, or ``None``.

    A tracker-key-shaped match (``<UPPER>-<digits>``) whose prefix is a
    well-known standard/crypto identifier (``SHA-256``, ``RFC-3339``) is
    not bookkeeping and is skipped — other patterns on the same comment
    are still considered.
    """
    for pattern in _SELF_REF_PATTERNS:
        for match in pattern.finditer(comment):
            token = match.group()
            prefix = token.split("-", 1)[0]
            if "-" in token and prefix in _TRACKER_KEY_FALSE_POSITIVES:
                continue
            return token
    return None


def scan_diff(text: str) -> list[tuple[int, str, str]]:
    return scan_diff_lines(iter_diff_lines(text))


def scan_diff_lines(lines: Iterable[DiffLine]) -> list[tuple[int, str, str]]:
    findings: list[tuple[int, str, str]] = []
    for line in lines:
        if line.kind is not DiffKind.ADDED or line.path is None or is_doc_path(line.path):
            continue
        if PRIVACY_MARKER in line.body:
            continue
        comment = _comment_text(line.path, line.body)
        if comment is None:
            continue
        match = _matches_self_ref(comment)
        if match is not None:
            findings.append((line.lineno, CATEGORY, match))
    return findings
