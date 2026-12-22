"""Which failures count toward the stall check that halts a repeating defect.

A causeless failure, one whose text says nothing about the work, and one that names no cause are dropped, so only
a repeating named defect halts its task. :mod:`teatree.core.modelkit.task_failure_taxonomy` names the kinds.
"""

from collections.abc import Iterable

from teatree.core.modelkit.task_failure_taxonomy import FailureKind, is_causeless, is_environmental

#: Environmental kinds whose repeated TEXT still says nothing about the work, so two
#: identical ones are one interruption repeated rather than one defect recurring. Deliberately
#: NARROWER than :data:`RECOVERY`'s environmental axis, the operator-DISPLAY axis:
#: ``result_error`` (except resume refusals), ``provision_failed``,
#: ``landing_unverified`` and ``lease_lost`` carry defect-specific
#: text, so the fingerprint check still discriminates them. ``harness_crash`` is out for the
#: same reason — a traceback names a code path, so a verbatim repeat of one is a defect
#: recurring and retryable, which is what put it in front of the stall at all.
_TEXT_UNINFORMATIVE: frozenset[str] = frozenset(
    {FailureKind.OUTAGE, FailureKind.HEAD_SUPERSEDED, FailureKind.RESUME_REFUSED, FailureKind.INTERRUPTED}
)

#: Kinds that are the ABSENCE of a NAME rather than a cause, so two of them are two
#: unrelated failures rather than one repeating defect. See task_failure_taxonomy on why
#: this is deliberately WIDER than :data:`_CAUSELESS`: the defect's own text is still
#: there underneath, so the fingerprint check discriminates them and is kept.
_UNNAMED: frozenset[str] = frozenset(
    {
        FailureKind.UNCLASSIFIED,
        FailureKind.UNRECORDED,
    },
)


def stall_fingerprints(kind_fingerprints: Iterable[tuple[str, str]]) -> list[str]:
    """The ``(kind, fingerprint)`` pairs' fingerprints that count toward the stall check.

    The single builder every ``last_two_fingerprints`` caller shares, so a causeless
    failure can never be dropped on one repair path and counted on another.

    :data:`_TEXT_UNINFORMATIVE` kinds are dropped here too — an outage or a resume refusal
    repeated verbatim is one interruption repeated, so freezing on its text is a halt
    the environment caused. That set is NARROWER than :func:`is_environmental`: a
    verbatim-repeating ``landing_unverified`` names a deterministic defect, and retrying
    it to the cap is the repair storm this stall check exists to prevent.
    """
    return [
        fingerprint
        for kind, fingerprint in kind_fingerprints
        if fingerprint and not is_causeless(kind) and kind not in _TEXT_UNINFORMATIVE
    ]


def stall_kinds(kinds: Iterable[str]) -> list[str]:
    """The failure kinds that count toward the NAMED-DETERMINISTIC stall check.

    The kind-side sibling of :func:`stall_fingerprints`, and the single builder every
    ``last_two_deterministic_kinds`` caller shares. This is the mechanism that actually
    carries ``runtime_ceiling``: its reason interpolates the breach, so two of them
    fingerprint DIFFERENTLY and the fingerprint filter never sees a collision to drop.

    Dropping rather than substituting a placeholder is load-bearing — one dropped kind
    between two identical named ones leaves them non-adjacent, so only two CONSECUTIVE
    named deterministic failures halt.
    """
    return [
        kind
        for kind in kinds
        if kind and kind not in _UNNAMED and not is_causeless(kind) and not is_environmental(kind)
    ]
