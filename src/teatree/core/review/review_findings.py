"""The per-session findings store and the bare-reference defang the dream modules share.

:class:`FindingsStore` records each finding's fingerprint so a recurring gate failure is observable
across sessions (``retro gate-failures``); :func:`find_bare_references` and
:func:`neutralize_bare_references` keep a published body free of unclickable bare references.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from teatree.core.overlays.forge_write_hook import forge_write_hook
from teatree.path_helpers import get_data_dir
from teatree.utils.close_keywords import CLOSE_KEYWORDS

_WHITESPACE_RE = re.compile(r"\s+")
_RECURRING_CLASS = "C"  # a recurring class with no enforcement: the one verdict a recorded finding carries


@dataclass(frozen=True, slots=True)
class ReviewFinding:
    """One recorded finding, plus its stable fingerprint."""

    body: str
    path: str
    line: int
    author: str

    @property
    def fingerprint(self) -> str:
        """A stable hash of the normalized body + file + line.

        Normalizing collapses whitespace and lowercases so cosmetic edits to
        the comment (re-wrapping, trailing spaces) don't defeat dedup, while
        a genuinely different finding on a different line still hashes apart.
        """
        normalized = _WHITESPACE_RE.sub(" ", self.body).strip().lower()
        seed = f"{normalized}\x1f{self.path}\x1f{self.line}"
        return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


class FindingsStore:
    """Durable per-key JSON store of recorded finding fingerprints.

    One file per key under the ``retro-findings`` data-dir namespace. Records
    accumulate across runs so a fingerprint recorded under several keys over
    time is observable as recurring.
    """

    def __init__(self, *, data_dir: Path | None = None) -> None:
        self._dir = data_dir if data_dir is not None else get_data_dir("retro-findings")

    def _path(self, pr_url: str) -> Path:
        slug = hashlib.sha256(pr_url.encode("utf-8")).hexdigest()[:16]
        return self._dir / f"{slug}.json"

    def load(self, pr_url: str) -> dict[str, str]:
        """Return the recorded ``fingerprint -> class`` map for *pr_url*."""
        path = self._path(pr_url)
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
        recorded = data.get("findings") if isinstance(data, dict) else None
        if not isinstance(recorded, dict):
            return {}
        return {str(k): str(v) for k, v in recorded.items()}

    def record(self, pr_url: str, findings: list[ReviewFinding]) -> None:
        """Persist each finding's fingerprint, merging over prior records."""
        self._dir.mkdir(parents=True, exist_ok=True)
        merged = self.load(pr_url)
        for finding in findings:
            merged[finding.fingerprint] = _RECURRING_CLASS
        payload = {"pr_url": pr_url, "findings": merged}
        self._path(pr_url).write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")

    def recurring_fingerprints(self, *, min_occurrences: int = 2) -> set[str]:
        """Fingerprints recorded across at least *min_occurrences* PRs.

        A finding whose fingerprint was already recorded under other keys is,
        by definition, recurring.
        """
        counts: dict[str, int] = {}
        if not self._dir.is_dir():
            return set()
        for path in self._dir.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            recorded = data.get("findings") if isinstance(data, dict) else None
            if not isinstance(recorded, dict):
                continue
            for fingerprint in recorded:
                counts[str(fingerprint)] = counts.get(str(fingerprint), 0) + 1
        return {fp for fp, count in counts.items() if count >= min_occurrences}


# Bare-reference detection primitives. A bare ``#1234`` / ``!99`` / Slack ts /
# forge URL interpolated verbatim into a published body would leak as
# an unclickable reference, so untrusted text is neutralized before
# it is published. These regexes + ``find_bare_references`` detect every form a
# bare reference can take; a reference already wrapped in a markdown / angle
# link, inside a fenced/blockquote verbatim span, or in a leading close trailer
# is excised first so it is never flagged.
_MARKDOWN_LINK_RE: Final[re.Pattern[str]] = re.compile(r"\[[^\]]*\]\([^)]*\)")
_ANGLE_LINK_RE: Final[re.Pattern[str]] = re.compile(r"<[^>\s]+(?:\|[^>]*)?>")
_FENCED_BLOCK_RE: Final[re.Pattern[str]] = re.compile(r"```.*?```", re.DOTALL)
_BLOCKQUOTE_LINE_RE: Final[re.Pattern[str]] = re.compile(r"^\s*>.*$", re.MULTILINE)
_BARE_ISSUE_RE: Final[re.Pattern[str]] = re.compile(r"(?<![\w/])([#!]\d+)\b")
_BARE_SLACK_TS_RE: Final[re.Pattern[str]] = re.compile(r"(?<![\w.])(\d{10}\.\d{6})(?![\w.])")
_BARE_URL_RE: Final[re.Pattern[str]] = re.compile(
    r"https?://(?:[\w.-]+\.)?(?:github\.com|gitlab\.com|notion\.so|notion\.site|slack\.com)/\S+",
)
_BODY_CLOSE_TRAILER_RE: Final[re.Pattern[str]] = re.compile(
    rf"^(?:{CLOSE_KEYWORDS}|refs?|relates?(?:\s*-\s*to|\s+to)?)(?:\s+part\s+of)?"
    r"(?::\s*|\s+)"
    r"(?:(?:[\w./-]+)?[#!]\d+|https?://\S+)\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def _strip_linked_spans(text: str) -> str:
    return _ANGLE_LINK_RE.sub(" ", _MARKDOWN_LINK_RE.sub(" ", text))


def strip_verbatim_blocks(text: str) -> str:
    """Excise fenced code blocks and ``>`` blockquotes before bare-ref matching.

    Replaces each verbatim span with a space so a bare ref reproduced from
    external content (a quoted PR/MR description, a pasted comment) keeps the
    source's id form. Spacing keeps character offsets from merging adjacent
    tokens into a spurious new pattern.
    """
    return _BLOCKQUOTE_LINE_RE.sub(" ", _FENCED_BLOCK_RE.sub(" ", text))


def _strip_body_close_trailers(text: str) -> str:
    """Excise leading auto-close / relates trailer lines before bare-ref matching.

    Replaces each matching line with a space so character offsets stay stable
    and adjacent tokens cannot accidentally merge into a new pattern.
    """
    return _BODY_CLOSE_TRAILER_RE.sub(" ", text)


def find_bare_references(text: str) -> list[str]:
    if not text:
        return []
    unlinked = _strip_linked_spans(text)
    unlinked = strip_verbatim_blocks(unlinked)
    unlinked = _strip_body_close_trailers(unlinked)
    refs: list[str] = []
    seen: set[str] = set()
    for pattern in (_BARE_ISSUE_RE, _BARE_SLACK_TS_RE):
        for match in pattern.finditer(unlinked):
            ref = match.group(0).rstrip(".,;:")
            if ref not in seen:
                seen.add(ref)
                refs.append(ref)
    return refs


def neutralize_bare_references(text: str) -> str:
    """Defang bare forge/Slack references so a published body has none.

    The text is untrusted: a bare ``#1234`` / ``!99`` / Slack
    ``ts`` / forge URL interpolated verbatim into a published body would leak
    as an unclickable bare reference. Each bare token is rewritten
    to a literal, non-auto-linking form — ``#N`` and ``!N`` become inline-code
    spans naming the kind (``issue N`` / ``MR N``) with the sigil dropped, a
    Slack ts becomes a code span with its dot replaced so the matcher no longer
    keys on it, and a forge/Notion/Slack URL becomes an angle autolink
    (clickable and excised by the scanner). The result passes
    :func:`find_bare_references` clean. URLs are wrapped first so a ``#`` in a
    URL fragment is protected inside the autolink before the ref pass runs.
    """
    text = _BARE_URL_RE.sub(lambda m: f"<{m.group(0)}>", text)
    text = _BARE_SLACK_TS_RE.sub(lambda m: f"`slack-ts {m.group(1).replace('.', '_')}`", text)

    def _ref(match: "re.Match[str]") -> str:
        token = match.group(1)
        kind = "issue" if token[0] == "#" else "MR"
        return f"`{kind} {token[1:]}`"

    neutralized = _BARE_ISSUE_RE.sub(_ref, text)

    forge_writes = forge_write_hook(unreadable="a quick action in the text cannot be neutralised")
    return neutralized if forge_writes is None else forge_writes.neutralize_quick_actions(neutralized)
