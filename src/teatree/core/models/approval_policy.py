"""The taint-floor approval seam — an untrusted action can never AUTO_APPROVE.

The single pure function every future "may this act autonomously?" caller consults.
Its load-bearing property is the ORDER of its two checks: the taint FLOOR is evaluated
FIRST and short-circuits, so a future permissive ``dial`` can widen the
owner-taint path but can never reach — let alone override — an untrusted-taint action.
A non-owner taint is ASK, full stop.

The default dial is empty (:func:`_ask_everything`, always ASK), so the seam is
structurally present and pinned by tests while behaviour stays byte-identical to
today: every directive still requires a human. An injected per-action-class dial changes only
the owner-taint branch, never the floor.
"""

from collections.abc import Callable
from enum import StrEnum

from teatree.core.models.provenance import Provenance

type Dial = Callable[[str], Decision]


class Decision(StrEnum):
    """The approval verdict for one action: ask a human, or proceed autonomously."""

    ASK = "ask"
    AUTO_APPROVE = "auto_approve"


# The closed vocabulary of action classes the dial governs. The first
# argument to :func:`approval_policy` is always one of these — the shared seam
# constant so the dial (:mod:`teatree.core.models.approval_dial`), its metrics
# (:mod:`teatree.core.models.approval_metrics`), and every ask-time caller name
# the same class rather than a drifting literal.
DIRECTIVE_ADMIT = "directive_admit"
ON_BEHALF_POST = "on_behalf_post"
PUBLIC_ISSUE_CREATE = "public_issue_create"
GATE_OR_POLICY_CHANGE = "gate_or_policy_change"
OWNER_MESSAGE_FILING = "owner_message_filing"
COORDINATOR_WATCH_RECORD = "coordinator_watch_record"

ACTION_CLASSES: frozenset[str] = frozenset(
    {
        DIRECTIVE_ADMIT,
        ON_BEHALF_POST,
        PUBLIC_ISSUE_CREATE,
        GATE_OR_POLICY_CHANGE,
        OWNER_MESSAGE_FILING,
        COORDINATOR_WATCH_RECORD,
    }
)


def _ask_everything(_action_class: str) -> Decision:
    """The dial: every action class asks a human (the empty, always-ASK dial)."""
    return Decision.ASK


def approval_policy(action_class: str, taint: str, *, dial: Dial | None = None) -> Decision:
    """Return the approval :class:`Decision` for *action_class* under *taint*.

    The taint FLOOR is the first branch and short-circuits: any taint other than
    :attr:`Provenance.OWNER` — public, web, colleague, blank, an unknown string —
    returns :attr:`Decision.ASK` BEFORE *dial* is ever consulted, so no dial can
    auto-approve an untrusted action. Only an owner-taint action reaches the dial
    (:func:`_ask_everything` — always ASK). This is the whole security
    guarantee: floor-first, never dial-first.
    """
    if taint != Provenance.OWNER:
        return Decision.ASK
    return (dial or _ask_everything)(action_class)
