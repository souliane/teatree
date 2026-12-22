"""Phrase tables and pure text predicates that classify WHY a run failed.

The evidence is always text — a dead sub-agent's result envelope, a FAILED attempt's stored
``error`` — and its readers sit on opposite sides of the module graph: the recorder chokepoint in
:mod:`teatree.agents.attempt_recorder`, the classifier in
:mod:`teatree.core.modelkit.task_failure_taxonomy`. ``teatree.agents`` and
``teatree.core`` share the ``domain`` layer and so cannot import each other; the
tables and the predicates over them therefore live in this dependency-free
foundation leaf, which every reader depends on downward.

Every predicate here answers "what does this text SAY?" and nothing more. What to
DO about a failure is a property of its named kind, not of a marker that happens to
be in the string, so it lives in one table in the taxonomy above
(:data:`~teatree.core.modelkit.task_failure_taxonomy.RECOVERY`).

Precision over recall: an outage death is rare relative to legit completions, so
a false positive (failing a genuine completion that merely *mentions* an API
error) is worse than a missed one. :func:`outage_signature_in_text` keys on
connection signatures that do not occur in normal phase-completion prose, and
treats the bare phrase "API Error" as outage ONLY when it co-occurs with a
connection phrase — a summary like "added API error handling" is not an outage.

:func:`quota_exhausted` applies the same discipline to a different question — did
a review BACKEND run out of capacity? — where the phrases ("rate limit", "429")
DO occur in normal prose, so the precision comes from scoping what may be scanned
rather than from the phrase list.
"""

import re

# Forge refusals and task classification share this marker outside Django.
CAPABILITY_MISSING_MARKER = "capability_missing:"

_CONNECTION_SIGNATURES = (
    "unable to connect to api",
    "connectionrefused",
    "connection refused",
    "failedtoopensocket",
    "failed to open socket",
    "safety classifier unavailable",
)

_API_ERROR_PHRASE = "api error"

_CONNECTION_COOCCURRENCE_PHRASES = (
    "connect",
    "socket",
    "network",
    "timed out",
    "timeout",
    "unreachable",
    "refused",
    "reset by peer",
)


def outage_signature_in_text(text: str) -> str:
    """Return the matched outage signature in *text*, or ``""`` for no outage.

    A direct connection signature returns itself; the generic "API Error" phrase
    counts only when a connection phrase co-occurs, returning
    ``"api error + <phrase>"``. Case-insensitive.
    """
    haystack = text.casefold()
    for signature in _CONNECTION_SIGNATURES:
        if signature in haystack:
            return signature
    if _API_ERROR_PHRASE in haystack:
        for phrase in _CONNECTION_COOCCURRENCE_PHRASES:
            if phrase in haystack:
                return f"{_API_ERROR_PHRASE} + {phrase}"
    return ""


#: Phrases a review backend emits on its own stderr when the ACCOUNT is out of
#: capacity — the run failed for want of quota, not for anything about the diff.
#: Same precision-over-recall discipline as :data:`_CONNECTION_SIGNATURES`, and it
#: needs it more: every one of these phrases occurs naturally in a REVIEW BODY
#: (a finding about missing backoff, a 429 in a pasted trace). The discipline is
#: enforced by WHERE the classifier is allowed to look, not by the phrase list —
#: see :func:`quota_exhausted`.
_QUOTA_SIGNATURES = (
    "usage limit",
    "rate limit",
    "quota",
    "insufficient credit",
    "plan limit",
    "429",
)


def quota_signature(text: str) -> str:
    """Return the matched quota-exhaustion signature in *text*, or ``""``.

    A raw substring scan, case-insensitive. It says only "this text contains an
    exhaustion phrase" — it does NOT say a run hit its quota, because these
    phrases are ordinary review prose. :func:`quota_exhausted` is the predicate
    that answers the real question; call that unless you are the one deciding
    what text is even eligible to be scanned.
    """
    haystack = text.casefold()
    for signature in _QUOTA_SIGNATURES:
        if signature in haystack:
            return signature
    return ""


def quota_exhausted(*, returncode: int, stderr: str) -> str:
    """The quota signature of a FAILED backend run, or ``""``.

    Two scoping rules keep :data:`_QUOTA_SIGNATURES` from firing on ordinary
    review prose, and they are why this predicate exists rather than callers
    scanning text themselves. A zero *returncode* is never exhaustion — the run
    did its work, whatever its output says. And only *stderr* is eligible —
    never the review body, whose findings routinely discuss rate limits and 429s.

    Getting either wrong costs hours of a cooled-down backend over a job that
    succeeded, so the decision lives here and is pinned by a false-positive test.
    """
    if returncode == 0:
        return ""
    return quota_signature(stderr)


#: Phrases a FAILED attempt carries when the agent PROCESS itself died rather than the work
#: failing — a raw Python traceback that reached the recorder, or an SDK ``ProcessError``.
#: The taxonomy classifies this shape ``HARNESS_CRASH`` and maps it to a retrying recovery
#: strategy: leaving it out would drop work for a reason unrelated to the work.
#:
#: Retrying is safe because the sweep is bounded TWICE: the repair-loop budget caps
#: iterations per ticket-phase, and two consecutive identical failures are escalated LOUDLY
#: instead of reopened — so a crash that is really deterministic halts and surfaces rather
#: than looping. Named here rather than inline in the taxonomy so the constant keeps its
#: provenance; the taxonomy is the single reader, the requeue predicate
#: this once had to stay in step with having been replaced by the kind -> strategy table.
TRACEBACK_HEADER = "traceback (most recent call last)"
HARNESS_CRASH_MARKERS = (
    TRACEBACK_HEADER,
    "processerror",
)

#: How :mod:`teatree.agents.cli_crash_report` opens the ``ProcessError`` it raises for a crashed ``claude`` child.
CLI_KILLED_WORDS = "Command killed by "
CLI_FAILED_WORDS = "Command failed"
_CLI_CRASH_REPORT = re.compile(
    rf"{re.escape(TRACEBACK_HEADER)}:\n(?:[ \t].*\n)*(?:\w+\.)*ProcessError: "
    rf"(?P<words>{re.escape(CLI_KILLED_WORDS)}(?:SIG\w+|signal \d+)|{re.escape(CLI_FAILED_WORDS)})"
    r"(?: \(exit code: -?\d+\))?(?:\n|$)",
    re.IGNORECASE,
)


def cli_crash_words(error: str) -> str | None:
    """The exit words of *error* when it is a traceback ending in the ``ProcessError`` of a crashed ``claude`` child.

    Only the traceback's own exception line decides it, because what follows is the child's untrusted stderr.
    """
    match = _CLI_CRASH_REPORT.match(error.strip())
    return match["words"] if match else None
