"""Does this text reproduce the operator's own raw words?.

A term list answers *"does this text contain a forbidden
token?"*; the quote-scanner answers *"does this text have the SHAPE of a
quotation?"*. Neither answers *"is this text someone's private message being
republished?"* — a body can be free of forbidden tokens, carry no quote-shaped
heading, and still be a verbatim paste of the operator's chat.

The question does not depend on who can read the destination: the operator's
words stay off every repository surface, private ones included, so nothing here
or in its callers consults repository visibility.

This module is pure detection: :func:`scan_body` asks whether a candidate
text reproduces one of the operator's messages, which the caller supplies (the
hook reads them from the session transcript, the server-side writers from the
recorded owner words). Nothing about those messages is persisted here. The
offending span a refusal names comes from the CANDIDATE text, which the writer
already holds.

Two windows, because verbatim paste concentrates in quotations but is not
confined to them: a run inside a quoted region (a blockquote line, a long
double-quoted span) refuses at :data:`QUOTED_RUN_WORDS`, while running prose
must reach :data:`PROSE_RUN_WORDS` before it counts — long enough that a
restated ticket title or a shared technical phrase cannot trip it.

A REFUSAL is fail-closed, but an inability to read the history, or a candidate
body the caller could not resolve, reports :data:`UNKNOWN` rather than :data:`CLEAN`,
so "I could not check" can never be mistaken for "I checked and it was fine".
"""

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal

from teatree.hooks._hook_state import shared_hook_state_root
from teatree.hooks._parser_primitives import is_fail_closed_sentinel as _is_fail_closed_sentinel
from teatree.hooks._quote_normalize import normalize_quotes

type Outcome = Literal["clean", "reproduced", "unknown"]

CLEAN: Final[Outcome] = "clean"
REPRODUCED: Final[Outcome] = "reproduced"
UNKNOWN: Final[Outcome] = "unknown"

# Words per fingerprinted run. Eight is short enough that a sentence lifted out
# of a paragraph still matches, and long enough that an ordinary turn of phrase
# shared by two independently-written texts does not.
SHINGLE_WORDS: Final[int] = 8

# Consecutive verbatim words that constitute reproduction, per window.
QUOTED_RUN_WORDS: Final[int] = 8
PROSE_RUN_WORDS: Final[int] = 40

MAX_FINGERPRINTS_PER_MESSAGE: Final[int] = 4000
SHINGLE_DIGEST_CHARACTERS: Final[int] = 16
_SPAN_CHARS: Final[int] = 200


@dataclass(frozen=True)
class Verdict:
    """One :func:`scan_body` answer.

    ``run`` carries the reproduced words in full (normalised, from the candidate
    body), ``span`` its first :data:`_SPAN_CHARS` characters and ``line`` the
    candidate line it starts on, on :data:`REPRODUCED`; ``reason`` carries why
    the check could not run on :data:`UNKNOWN`.
    """

    outcome: Outcome
    span: str = ""
    words: int = 0
    reason: str = ""
    line: str = ""
    run: tuple[str, ...] = ()


# A fenced block is a technical artifact the agent is expected to reproduce
# verbatim (a command, a log, a diff), not the operator's voice — excluded from
# both the recorded message and the scanned body so reproducing one is never a
# finding. Inline code and URLs are excluded for the same reason.
#
# The close marker is REQUIRED (no ``\Z`` end-of-string fallback
# review Blocker 3): the fallback let one stray, unterminated opening fence
# excise everything from that point to the end of the body, so a single
# ``` line anywhere made the entire remainder invisible to the scan. An
# unterminated fence is left as ordinary text instead — undercounting a
# malformed fence as prose is the safe direction; over-excising is not.
_FENCE_RE: Final[re.Pattern[str]] = re.compile(r"^[ \t]*(?:```|~~~).*?^[ \t]*(?:```|~~~)", re.MULTILINE | re.DOTALL)
_INLINE_CODE_RE: Final[re.Pattern[str]] = re.compile(r"`[^`\n]*`")
_URL_RE: Final[re.Pattern[str]] = re.compile(r"\b\w+://\S+")
_WORD_RE: Final[re.Pattern[str]] = re.compile(r"[0-9a-z]+(?:'[a-z]+)*")

_BLOCKQUOTE_RE: Final[re.Pattern[str]] = re.compile(r"^[ \t]*>+[ \t]?(.*)$", re.MULTILINE)
# 20 chars is the length the quote-scanner already uses to tell a real
# quotation from an incidentally-quoted word.
_QUOTED_SPAN_RE: Final[re.Pattern[str]] = re.compile(r'"([^"\n]{20,})"')


def _words(text: str) -> list[str]:
    """Lower-cased word tokens, with code and URLs excised.

    Quotes are normalised FIRST so a contraction tokenises identically
    regardless of which apostrophe glyph it carries: :func:`_quoted_regions`
    already normalises before extracting a quoted span, and the recorder and
    the plain-prose window must shingle a smart-quoted operator message the
    same way or the two windows silently diverge.
    """
    stripped = _URL_RE.sub(" ", _INLINE_CODE_RE.sub(" ", _FENCE_RE.sub(" ", normalize_quotes(text))))
    return _WORD_RE.findall(stripped.lower())


def _blanked(match: re.Match[str]) -> str:
    return re.sub(r"[^\n]", " ", match.group(0))


type PlacedWord = tuple[str, int, int]


def _placed_words(body: str) -> list[PlacedWord]:
    """Each word :func:`_words` reads from *body*, with the character range it spans in *body*."""
    normalized = normalize_quotes(body)
    masked = _URL_RE.sub(_blanked, _INLINE_CODE_RE.sub(_blanked, _FENCE_RE.sub(_blanked, normalized)))
    lowered = [(low, index) for index, char in enumerate(masked) for low in char.lower()]
    return [
        (match.group(), lowered[match.start()][1], lowered[match.end() - 1][1] + 1)
        for match in _WORD_RE.finditer("".join(low for low, _index in lowered))
    ]


def run_span(body: str, run: Sequence[str]) -> tuple[int, int] | None:
    """The character range of *body* from the first word of *run* to its last, ``None`` when it cannot be placed.

    *run* holds words as :func:`scan_body` reports them, so code and URLs the scan reads past lie inside the range.
    """
    placed = _placed_words(body)
    words = [word for word, _start, _end in placed]
    return next(
        (
            (placed[i][1], placed[i + len(run) - 1][2])
            for i in range(len(words) - len(run) + 1)
            if words[i : i + len(run)] == list(run)
        ),
        None,
    )


def _line_where_run_starts(body: str, run: list[str]) -> str:
    """The *body* line where *run* starts, ``""`` when it cannot be placed."""
    span = run_span(body, run[:SHINGLE_WORDS])
    if span is None:
        return ""
    normalized = normalize_quotes(body)
    return normalized[normalized.rfind("\n", 0, span[0]) + 1 :].split("\n", 1)[0].strip()


def _quoted_regions(text: str) -> str:
    """The blockquote lines and long double-quoted spans of ``text``, joined."""
    normalized = normalize_quotes(text)
    parts = [*_BLOCKQUOTE_RE.findall(normalized), *_QUOTED_SPAN_RE.findall(normalized)]
    return "\n".join(parts)


type Shingle = tuple[str, ...]


def _shingles(words: list[str]) -> list[Shingle]:
    return [tuple(words[i : i + SHINGLE_WORDS]) for i in range(len(words) - SHINGLE_WORDS + 1)]


def _shingle_digest(shingle: Shingle) -> str:
    return hashlib.sha256(" ".join(shingle).encode()).hexdigest()[:SHINGLE_DIGEST_CHARACTERS]


def shingle_digests(text: str) -> frozenset[str]:
    """The hashes of *text*'s shingles: all a store needs to recognise the text again without keeping it."""
    return frozenset(_shingle_digest(shingle) for shingle in _shingles(_words(text))[:MAX_FINGERPRINTS_PER_MESSAGE])


def _longest_run(words: list[str], known: frozenset[Shingle], digests: frozenset[str] = frozenset()) -> tuple[int, int]:
    """Start index and word length of the longest run of ``words`` present in ``known`` or ``digests``."""
    best_start = best_len = 0
    run_start: int | None = None
    for index, shingle in enumerate(_shingles(words)):
        if shingle not in known and not (digests and _shingle_digest(shingle) in digests):
            run_start = None
            continue
        if run_start is None:
            run_start = index
        length = index - run_start + SHINGLE_WORDS
        if length > best_len:
            best_start, best_len = run_start, length
    return best_start, best_len


def scan_body(
    body: str, *, operator_messages: Sequence[str | frozenset[str]] | None, prose_run_words: int = PROSE_RUN_WORDS
) -> Verdict:
    """Whether ``body`` reproduces one of ``operator_messages`` verbatim.

    A message is its text, or the :func:`shingle_digests` of a text a store keeps as hashes only.

    ``None`` means the session's history could not be read, which is
    :data:`UNKNOWN`; an empty sequence is a session with nothing to reproduce.

    The quoted window is tested first — it is where verbatim paste concentrates
    and where the shorter :data:`QUOTED_RUN_WORDS` threshold applies — then the
    whole body at *prose_run_words* (:data:`PROSE_RUN_WORDS` unless a caller holds a stricter line).

    A ``body`` the command parser could not resolve (a missing ``--body-file``,
    an unexpanded ``$VAR``, a stdin body) carries an injected fail-closed
    sentinel rather than real content. Readable fragments are still checked;
    an unresolved fragment makes an otherwise clean result :data:`UNKNOWN`.
    """
    unreadable = _is_fail_closed_sentinel(body)
    body = "\n".join(line for line in body.split("\n") if not _is_fail_closed_sentinel(line))
    if not body:
        reason = (
            "the publish body could not be resolved before the command runs"
            if unreadable
            else "this session's transcript could not be read"
            if operator_messages is None
            else ""
        )
        return Verdict(UNKNOWN if reason else CLEAN, reason=reason)
    if operator_messages is None:
        return Verdict(UNKNOWN, reason="this session's transcript could not be read")
    known = frozenset(
        shingle
        for message in operator_messages
        if isinstance(message, str)
        for shingle in _shingles(_words(message))[:MAX_FINGERPRINTS_PER_MESSAGE]
    )
    kept_as_hashes = frozenset().union(*(m for m in operator_messages if not isinstance(m, str)))
    if not known and not kept_as_hashes and not unreadable:
        return Verdict(CLEAN)
    for source, threshold in ((_quoted_regions(body), QUOTED_RUN_WORDS), (body, prose_run_words)):
        words = _words(source)
        start, length = _longest_run(words, known, kept_as_hashes)
        if length >= threshold:
            run = words[start : start + length]
            return Verdict(
                REPRODUCED,
                span=" ".join(run)[:_SPAN_CHARS],
                words=length,
                line=_line_where_run_starts(body, run)[:_SPAN_CHARS],
                run=tuple(run),
            )
    if unreadable:
        return Verdict(UNKNOWN, reason="the publish body could not be resolved before the command runs")
    return Verdict(CLEAN)


def format_block_message(verdict: Verdict) -> str:
    """The PreToolUse deny reason for a reproduced operator message."""
    return (
        "BLOCKED: verbatim operator-paste gate. This body reproduces "
        f"{verdict.words} consecutive words of a message the operator sent in this session, "
        f'starting on this line: "{verdict.line or verdict.span}". Their private words are not yours to publish — '
        "paraphrase that line into your own author-voice summary. This is independent of any term list, so "
        "substituting a word will not clear it. Rephrase without the quoted span or ask the owner. "
        "Ask the owner to review the wording before publishing; no recorded owner grant passes this gate."
    )


def format_unknown_message(verdict: Verdict) -> str:
    """The stderr NOTE for a check that could not run — never reported as clean."""
    return (
        f"NOTE: verbatim operator-paste gate could NOT check this body — {verdict.reason}. "
        "This is UNKNOWN, not a clean scan: verify by hand that the body does not reproduce the "
        "operator's own messages before it reaches a public surface.\n"
    )


def log_decision(*, decision: str, verdict: Verdict, ledger: Path | None = None) -> None:
    """Append one audit record — the span itself is deliberately NOT written.

    The ledger describes the operator's session, not the clone the hook runs from, so it is never per-checkout.
    """
    record = {
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
        "decision": decision,
        "outcome": verdict.outcome,
        "words": verdict.words,
        "reason": verdict.reason,
    }
    try:
        target = ledger if ledger is not None else shared_hook_state_root() / "verbatim-paste.jsonl"
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
    except (OSError, RuntimeError):
        return
