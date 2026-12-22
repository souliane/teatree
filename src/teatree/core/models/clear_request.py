"""The control plane's per-diff CLEAR inputs and the error raised when issuing one is refused."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket


class ClearIssuanceError(ValueError):
    """A per-diff CLEAR was rejected at issue time — the §17.4.2/§17.8 contract failed."""


@dataclass(frozen=True, slots=True)
class ClearRequest:
    """The control plane's per-diff CLEAR inputs (BLUEPRINT §17.4.2), validated as a unit.

    A single value object so the guarded factory (:meth:`MergeClear.issue`)
    takes one argument instead of the irreducible §17.4.2 field list — the
    contract is the dataclass, not a long parameter list.
    """

    pr_id: int
    slug: str
    reviewed_sha: str
    reviewer_identity: str
    gh_verify_result: str = "green"
    blast_class: str = "logic"
    ticket: "Ticket | None" = None
    human_authorizer: str = ""
    actor_kind: str = "hand_session"
    delegation: str = "none"
    executing_loop_identity: str = "merge-loop"
    # The forge the merge transport must bind to ("gitlab"), resolved
    # by ``teatree.core.merge.host_kind.resolve_host_kind`` at issuance and
    # persisted, so a ticketless CLEAR — a managed-repo MR with no teatree Ticket
    # — still names its forge unambiguously across the control-plane → loop
    # handoff. An unknown token is refused by ``issue``; blank is only ever
    # written by a caller that bypasses ``ticket clear``.
    host_kind: str = ""
    # The human-authorized PENDING-checks expedite waiver (§17.4.3). Both
    # are empty for a normal CLEAR. When set, ``issue()`` accepts a ``pending``
    # snapshot ONLY when the linked ticket is flagged expedited, a human authoriser
    # is recorded, and ``local_ci_green_sha`` is a full SHA equal to ``reviewed_sha``
    # (the local-full-CI-green attestation bound to the exact reviewed tree). A
    # ``failed`` snapshot is refused unconditionally — expedite can never waive it.
    expedite_authorizer: str = ""
    local_ci_green_sha: str = ""
    # ``ticket clear`` sets it when the reviewer is the approver the product-merge rule counted at this head.
    approved_at_head: bool = False
