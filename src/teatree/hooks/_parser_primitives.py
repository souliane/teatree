r"""Leaf primitives shared by the pre-publish command parser and its helpers.

Extracted from :mod:`teatree.hooks._command_parser` to break the genuine import
cycle it had with :mod:`teatree.hooks._body_file_resolution`: the body-file
resolver needs the fail-closed sentinels + the ``attached_value`` / ``read_file_arg``
helpers, but ``_command_parser`` also calls back into the resolver. Hosting the
shared primitives in this dependency-free LEAF lets both modules import DOWN into
it (one-directional) instead of reaching sideways into each other, so the lazy
call-time imports the cycle previously forced are no longer needed.

The module imports only the stdlib; it must never import another
``teatree.hooks`` module, so it stays a true leaf every parser module can depend
on.
"""

import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final

# Inline ``KEY=value`` env-assignment prefix bash applies to the following
# command word. Matched at a segment's leading run so an env-prefixed publish
# verb (``ENV=1 git commit``) is still reached. A dependency-free copy lives here
# (the leaf must not import another ``teatree.hooks`` module); the parser layers
# re-export it under their historical names.
_ENV_ASSIGNMENT_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)

# Sentinel string that downstream scanning treats as a HIGH match. Any
# indirect or undecodable body source surfaces this so the gate fails
# closed (review CRITICAL #5 round 1, round-2 #4).
#
# The wording must NOT itself match any quote-scanner HIGH pattern,
# otherwise the gate self-matches its own injected sentinel and reports
# a bogus user-quote finding on a body it never actually saw (the
# old "the user said: …" phrasing tripped ``the-user-said-colon``). The
# sentinel is recognised explicitly by :func:`is_fail_closed_sentinel`
# so a scanner can fail closed on a NAMED reason instead of an
# accidental content-pattern self-match.
# Every user-derived text source drops NUL (command, file, JSON field, ANSI-C escape), so only the parser writes one.
REASON_MARKER: Final[str] = "\x00"
FAIL_CLOSED_SENTINEL: Final[str] = (
    REASON_MARKER + "[teatree-gate] pre-publish scanner could not resolve a body source; failing closed"
)


# A SECOND fail-closed sentinel for the body sources that are FUNDAMENTALLY
# unavailable at PreToolUse -- an unexpanded ``$VAR`` (the value is not in the
# hook env) and a stdin body (``gh api --input -``, ``git commit -F -``). The
# generic :data:`FAIL_CLOSED_SENTINEL` covers a missing/unreadable FILE, where
# the actionable advice is "the file is missing"; these two cases need the
# OPPOSITE advice (write the body to an absolute file and pass ``--body-file
# <abspath>``), so they carry a distinct sentinel the gate maps to a distinct,
# actionable message. The block is identical -- both sentinels fail
# closed -- only the operator-facing reason differs. It too must not self-match
# any quote-scanner HIGH pattern.
UNAVAILABLE_BODY_SOURCE_SENTINEL: Final[str] = (
    REASON_MARKER + "[teatree-gate] pre-publish body source is unavailable before the command runs; failing closed"
)
NAMED_FAIL_CLOSED_PREFIX: Final[str] = REASON_MARKER + "[teatree-gate] fail closed: "
BODY_SOURCE_SENTINELS: Final[frozenset[str]] = frozenset({FAIL_CLOSED_SENTINEL, UNAVAILABLE_BODY_SOURCE_SENTINEL})


def is_fail_closed_sentinel(text: str) -> bool:
    """Return True iff ``text`` carries an INJECTED fail-closed sentinel.

    The parser emits a sentinel as its own discrete payload fragment for every
    unresolvable/ambiguous body source, and the fragments are joined by newlines
    — so a genuinely-injected sentinel is always a standalone newline-delimited
    line equal to :data:`FAIL_CLOSED_SENTINEL` or
    :data:`UNAVAILABLE_BODY_SOURCE_SENTINEL`. The gate fails closed on either
    NAMED reason; both spellings are recognised here so every
    downstream gate (quote-scanner, AI-signature) keeps failing
    closed regardless of which body-source class injected the sentinel.

    A body that merely MENTIONS a sentinel as inert prose inside a
    properly-quoted argument value (a commit message or PR body that
    DISCUSSES the gate) embeds the phrase mid-line, not as a standalone
    line. That is not a quoting hazard — the argument is correctly quoted —
    so the line-exact test allows it while every genuine injection (the
    sentinel on its own line) still fails closed.
    """
    return any(line in BODY_SOURCE_SENTINELS or line.startswith(NAMED_FAIL_CLOSED_PREFIX) for line in text.split("\n"))


def is_unavailable_body_source_sentinel(text: str) -> bool:
    """Return True iff ``text`` carries an injected UNAVAILABLE-body-source sentinel.

    Distinguishes the ``$VAR`` / stdin class (fundamentally unavailable before
    the command runs) from a missing/unreadable FILE, so the gate can render the
    actionable "write the body to an absolute file and use ``--body-file
    <abspath>``" message for it instead of the misleading "body file is missing"
    one. Line-exact for the same inert-prose reason as
    :func:`is_fail_closed_sentinel`.
    """
    return any(line.strip() == UNAVAILABLE_BODY_SOURCE_SENTINEL for line in text.split("\n"))


def read_file_arg(path: str, base: Path | None = None) -> str | None:
    """Return the text of ``path``, trying ``base / path`` as a fallback.

    The bare ``path`` is read first (an absolute path, or one relative to the
    process cwd). When that fails and ``base`` is set, the same path is retried
    relative to ``base`` -- the dir whose repo a ``git commit`` LANDS in. At
    PreToolUse the cold hook subprocess's cwd has often reset away from the
    worktree, so a ``git -C <worktree> commit -F <relpath>`` body file is
    unreadable from the cwd yet readable from the commit's own repo dir.
    Resolving against ``base`` lets the gate scan that body and apply the
    private-repo carve-out instead of fail-closing on an unread body.
    """
    candidates = [Path(path)]
    if base is not None and not Path(path).is_absolute():
        candidates.append(base / path)
    for candidate in candidates:
        try:
            return candidate.read_text(encoding="utf-8").replace(REASON_MARKER, "")
        except (OSError, UnicodeDecodeError):
            continue
    return None


def attached_value(token: str, prefix: str) -> str | None:
    """Return the attached value of ``-X<value>`` / ``-X=<value>``, if any.

    Returns the substring AFTER ``prefix`` when ``token`` starts with the
    prefix and is strictly longer than it. ``-X=value`` strips the
    leading ``=`` so callers see the bare payload.
    """
    if token.startswith(prefix) and len(token) > len(prefix):
        return token[len(prefix) :].removeprefix("=")
    return None


@dataclass(frozen=True, slots=True)
class ClusterValue:
    prefix: str
    value: str
    raw: str
    offset: int
    later: bool


def short_cluster_values(token: str, flags: frozenset[str], raw: str = "") -> list[ClusterValue]:
    """Every candidate value letter in a short cluster, with its source span."""
    if token.startswith("--") or not token.startswith("-"):
        return []
    candidates: list[ClusterValue] = []
    for at in range(1, len(token)):
        if not token[at].isalpha():
            break
        if f"-{token[at]}" in flags:
            candidates.append(
                ClusterValue(
                    token[: at + 1],
                    token[at + 1 :].removeprefix("="),
                    raw or token,
                    at + 1 + (token[at + 1 :].startswith("=")),
                    at > 1,
                )
            )
    return candidates


# THE catalogue of body-bearing names, in the snake_case spelling a ``gh``/``glab
# api`` field assignment uses. A name belongs here when the forge renders its
# value back to readers as free prose the author typed: GitHub spells an
# issue/PR/comment body ``body``, GitLab spells an issue/MR body ``description``
# and a commit comment ``note``, and both spell a merge's own prose with the
# ``*commit_message``/``commit_title`` family.
#
# Enum, id and coordinate fields (``state``, ``assignee_id``, ``branch``,
# ``path``) hold no prose. ``name`` is endpoint-sensitive: release APIs render it
# as their public title, while most other endpoints use it as an identifier. The
# API walker narrows that field to release routes so ordinary ``$VAR`` plumbing
# does not inherit an unnecessary fail-closed surface.
BODY_FIELD_NAMES: Final[frozenset[str]] = frozenset(
    {
        "body",
        "commit_message",
        "commit_title",
        "content",
        "description",
        "merge_commit_message",
        "message",
        "name",
        "note",
        "squash_commit_message",
        "tag_message",
        "title",
    },
)

# The subset that also names a body-bearing CLI long option. Stated rather than
# derived by subtraction, because the two grammars have different reach: the
# field walker only runs under a ``gh``/``glab`` leader, where every call is a
# forge API call, while the long-option walker runs on EVERY command segment —
# so ``--content``/``--note`` there would start eating the next token of whatever
# unrelated tool spells an option that way. The spellings differ too: the API's
# ``commit_message`` is a CLI's ``--commit-message``, so no derivation is even
# correct once a multi-word field exists.
BODY_LONG_OPTION_FIELDS: Final[frozenset[str]] = frozenset({"body", "description", "message", "title"})

# Short body flags the every-segment walker reads. ``gh`` spells ``-d`` as the boolean
# ``--draft``, so the description short flag is ``glab``-only.
BODY_SHORT_FLAGS: Final[frozenset[str]] = frozenset({"-m", "-b"})
GLAB_BODY_SHORT_FLAGS: Final[frozenset[str]] = frozenset({"-d"})

# ``git`` verbs whose ``-m``/``-F`` message is published with the object it creates.
GIT_MESSAGE_VERBS: Final[frozenset[str]] = frozenset({"commit", "tag"})

# Attached spellings of the ``gh``/``glab api`` field flags. pflag accepts
# ``--field=body=x`` / ``-fbody=x`` exactly as it accepts the spaced form, so the
# publish-DETECTION method resolver and the body/secret EXTRACTORS all read them
# through :func:`attached_api_field` rather than each recognising their own subset.
_API_FIELD_ATTACHED_PREFIXES: Final[tuple[str, ...]] = ("--field=", "--raw-field=", "-f", "-F")


def attached_api_field(token: str) -> str | None:
    """Return the ``name=value`` assignment an ATTACHED api field flag carries.

    The required ``=`` in the value is what keeps an ``=``-free ``-F<path>`` —
    the ``--body-file`` short form :func:`_body_file_resolution._short_f_body_file`
    owns — out of the field grammar.
    """
    for prefix in _API_FIELD_ATTACHED_PREFIXES:
        value = attached_value(token, prefix)
        if value is not None and "=" in value:
            return value
    return None


def canonical_leader(word: str) -> str:
    """Return the basename of a program word (``/usr/bin/gh`` → ``gh``, ``./gh`` → ``gh``).

    A path-qualified or relative program word names the SAME executable as its
    bare basename, so the leak/publish detectors compare on the basename to close
    the ``/usr/bin/gh`` / ``./gh`` path-form bypass. Mirrors
    :func:`forge_subcommand.basename`.
    """
    return PurePosixPath(word).name
