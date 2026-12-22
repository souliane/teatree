"""A self-review's code nits: the keys it names, and which of them no longer hold the push."""

from dataclasses import replace
from typing import TYPE_CHECKING

from teatree.core.models.finding_standard import is_code_nit
from teatree.core.models.ticket import Ticket
from teatree.core.repair_loop import max_phase_iterations

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from teatree.core.models.self_review import FindingKey, HeldFinding, JudgedKeys, SelfReview


def code_nit_keys(findings: "Iterable[HeldFinding]") -> "frozenset[FindingKey]":
    return frozenset(held.key for held in findings if is_code_nit(held.finding))


def open_nits(review: "SelfReview") -> "tuple[HeldFinding, ...]":
    """The code nits of *review* the run still fixes before the push: those no fix round settled."""
    return tuple(held for held in review.findings if is_code_nit(held.finding) and held.key not in review.nits_settled)


def with_nits_settled(
    review: "SelfReview", nit_rounds: "Collection[JudgedKeys]", ticket: Ticket, *, attempt_pk: int
) -> "SelfReview":
    """*review* with the code nits that no longer hold the push: each nit gets one fix round.

    A nit an earlier completed fix round already carried is settled, and once the cycle spent its rounds on
    nits every nit is: a reviewer naming new nits at every lap never holds the change for good. Once the
    change has shipped, a nit is recorded only.
    """
    nits = code_nit_keys(review.findings)
    earlier = [round_ for round_ in nit_rounds if round_.attempt_pk < attempt_pk]
    if ticket.state not in Ticket.pre_ship_states() or len(earlier) >= max_phase_iterations(ticket, "reviewing"):
        settled = nits
    else:
        settled = nits & frozenset(key for round_ in earlier for key in round_.keys)
    return replace(review, nits_settled=settled) if settled else review
