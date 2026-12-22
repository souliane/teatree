r"""Body extraction for the ``t3`` posting verbs whose body is a positional argument.

Split out of :mod:`teatree.hooks._command_parser` to keep that module under the
module-health LOC cap. ``t3 review post-comment REPO MR NOTE`` carries its body as
the positional ``NOTE`` and ``t3 <overlay> notify send|dm BODY`` as the positional
``BODY``, not as a ``--body``/``--message`` flag, so the generic body-flag walkers
find nothing there. :data:`POSITIONAL_BODIES` names each verb, where its body sits
among the positionals and which of its options take a value (so an option's value
is never counted as a positional); a conformance test holds the table to the CLI.

``review post-comment`` also takes a ``--body-file`` and an inline ``--file``
diff ANCHOR — a SOURCE path, not a body file. Its ``--body-file`` body is read HERE
through the same :mod:`_body_file_resolution` machinery, fail-closed when
unreadable, and the caller skips the generic body-file walker for the segment so
the anchored source is never scanned. The inline ``-m`` / ``--body`` body is still
scanned by the generic body-flag walker that runs before this module on every
segment.

The leader is canonicalised up to the ``t3`` executable before recognition, so an
env-prefixed (``FOO=bar t3 …``) or path-form (``./t3``, ``/usr/local/bin/t3``)
invocation gets the same scanning as a bare ``t3`` leader, consistent with how the
surrounding parser normalises a segment's leader.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Final

from teatree.hooks._publish_detection import _ENV_ASSIGNMENT_RE

if TYPE_CHECKING:
    from teatree.hooks._body_file_resolution import BodyFileContext


@dataclass(frozen=True, slots=True)
class PositionalBody:
    """Where a posting verb's body sits among its positionals, and the options that take a value.

    ``reads_body_file`` marks the verb whose ``--body-file`` is read here and whose
    ``--file`` is a diff anchor the generic body-file walker must not read.
    """

    position: int
    value_options: frozenset[str]
    reads_body_file: bool = False


_NOTIFY_VALUE_OPTIONS: Final[frozenset[str]] = frozenset({"--idempotency-key", "--user-id", "--kind", "--overlay"})

#: The ``t3`` posting verbs whose body is positional, keyed by their ``(group, verb)`` words.
POSITIONAL_BODIES: Final[Mapping[tuple[str, str], PositionalBody]] = {
    ("review", "post-comment"): PositionalBody(
        2, frozenset({"--file", "--line", "--evidence-json", "--body-file", "-m", "--body"}), reads_body_file=True
    ),
    ("notify", "send"): PositionalBody(0, _NOTIFY_VALUE_OPTIONS),
    ("notify", "dm"): PositionalBody(0, _NOTIFY_VALUE_OPTIONS),
}

# The ``--body-file`` flag on a ``t3 review`` post: a FILE whose content
# is the published body, distinct from the ``--file`` diff anchor (a SOURCE path
# that must stay unscanned).
_T3_REVIEW_BODY_FILE_FLAG: Final[str] = "--body-file"

# The POSIX end-of-options marker. Typer requires it to pass a positional body
# that itself starts with ``-``; everything after it is a positional.
_END_OF_OPTIONS: Final[str] = "--"


def _t3_leader_index(words: list[str]) -> int | None:
    """Return the index of the ``t3`` executable word, or ``None``.

    The leader is canonicalised up to the ``t3`` executable: leading
    ``KEY=value`` env assignments are skipped via the same permissive
    :data:`_publish_detection._ENV_ASSIGNMENT_RE` the publish-detection layer
    uses to classify the segment, and a path-form leader is reduced to its
    basename, so ``t3``, ``./t3``, ``/usr/local/bin/t3``, ``FOO=bar t3`` and
    ``foo=bar t3`` all resolve to the ``t3`` executable.
    """
    for i, word in enumerate(words):
        if _ENV_ASSIGNMENT_RE.fullmatch(word):
            continue
        return i if PurePosixPath(word).name == "t3" else None
    return None


def _posting_verb(words: list[str]) -> tuple[int, PositionalBody] | None:
    """Return the index of a :data:`POSITIONAL_BODIES` verb word and its entry, or ``None``.

    The segment is such a post iff its leader is the ``t3`` executable
    (:func:`_t3_leader_index`) and a group word is immediately followed by its verb.
    The overlay word between ``t3`` and the group is arbitrary, so the group is
    located by scan rather than fixed position.
    """
    leader = _t3_leader_index(words)
    if leader is None:
        return None
    for i in range(leader + 1, len(words) - 1):
        if (body := POSITIONAL_BODIES.get((words[i], words[i + 1]))) is not None:
            return i + 1, body
    return None


def _positional_body(words: list[str], raws: list[str], verb_index: int, body: PositionalBody) -> str | None:
    """Return the positional body after the verb at *verb_index*, or ``None``.

    Walks the tokens AFTER the verb, skipping options (and the value of a
    value-taking option), and returns the positional at ``body.position``. A
    standalone ``--`` end-of-options marker is consumed; every token after it is a
    positional, so a dash-leading body (which Typer requires ``--`` to pass) is
    captured rather than mistaken for an option. ``None`` when too few positionals
    are present. The body is passed through :func:`resolve_inline_body_value` (with
    the token's verbatim source span from ``raws``) so a LIVE ``$(cat <path>)`` /
    ``$VAR`` body resolves to its real content while a single-quoted INERT
    ``$(...)`` a multiline body merely MENTIONS is scanned verbatim rather than
    fail-closed; consistent with the inline body flags.
    """
    from teatree.hooks._inline_body_resolution import resolve_inline_body_value

    positionals: list[tuple[str, str]] = []
    i = verb_index + 1
    n = len(words)
    end_of_options = False
    while i < n:
        word = words[i]
        if not end_of_options and word == _END_OF_OPTIONS:
            end_of_options = True
            i += 1
            continue
        if not end_of_options and word.startswith("-"):
            i += 2 if word in body.value_options and "=" not in word else 1
            continue
        positionals.append((word, raws[i]))
        if len(positionals) > body.position:
            value, raw = positionals[body.position]
            return resolve_inline_body_value(value, None, raw)
        i += 1
    return None


def _t3_review_body_file_payload(words: list[str], payloads: list[str], ctx: "BodyFileContext") -> None:
    """Append the body referenced by a ``t3 review`` post's ``--body-file <path>``.

    Resolves ONLY the ``--body-file`` flag — never the ``--file`` diff anchor —
    through the shared :func:`_body_file_resolution.append_file_payload`, so a
    relative path resolves against the command's ``cd`` dir, an in-command
    heredoc/redirect body is paired, and an unreadable file fails closed (a
    public MR post whose body the gate cannot read must hard-block). Both the
    space-separated (``--body-file <path>``) and equals (``--body-file=<path>``)
    spellings are handled.
    """
    from teatree.hooks._body_file_resolution import append_file_payload
    from teatree.hooks._parser_primitives import attached_value

    i = 0
    n = len(words)
    while i < n:
        word = words[i]
        if word == _T3_REVIEW_BODY_FILE_FLAG and i + 1 < n:
            append_file_payload(words[i + 1], payloads, ctx, fail_closed=True)
            i += 2
            continue
        attached = attached_value(word, _T3_REVIEW_BODY_FILE_FLAG + "=")
        if attached is not None:
            append_file_payload(attached, payloads, ctx, fail_closed=True)
        i += 1


def append_t3_positional_body(words: list[str], raws: list[str], payloads: list[str], ctx: "BodyFileContext") -> bool:
    """Append a positional-body post's body; report whether the caller must skip the body-file walker.

    For a :data:`POSITIONAL_BODIES` segment the positional body is appended to
    ``payloads`` (via :func:`_positional_body`). ``raws`` carries each WORD token's
    verbatim source span (parallel to ``words``) so the resolver can tell a
    single-quoted INERT ``$(...)`` from a live one. For ``review post-comment`` the
    ``--body-file`` content is appended too (via :func:`_t3_review_body_file_payload`,
    with ``ctx`` the body-file resolution context) and ``True`` is returned, so
    the caller SKIPS the generic body-file walker and the inline ``--file`` anchor is
    never scanned as the published body. Any other segment returns ``False``.
    """
    found = _posting_verb(words)
    if found is None:
        return False
    verb_index, body = found
    text = _positional_body(words, raws, verb_index, body)
    if text is not None:
        payloads.append(text)
    if not body.reads_body_file:
        return False
    _t3_review_body_file_payload(words, payloads, ctx)
    return True
