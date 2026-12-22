"""Review-DONE reaction chokepoint on colleague MRs.

A *review claim* is any signal that tells colleagues "this MR is being
reviewed" — the ``:eyes:`` reaction on a review-broadcast message and the
``slack.review_intent`` dispatch the loop routes to ``t3:reviewer``. The
binding discipline:

1. **Claim only at review-DONE, never at discovery.** The ``:eyes:``
    reaction is a claim; posting it the moment a scanner *finds* an open
    colleague MR tells colleagues the review is happening before any work
    has been done. Discovery scanners therefore never react ``:eyes:`` —
    they only queue the reviewer dispatch (the discovery-time filtering and
    dedup live in :mod:`teatree.loop.review_claim_signals`, carved below the
    scanners). The engagement/outcome reaction is posted by the FSM
    transition path (``add_reactions_for_transition``) once a review
    actually lands — this module is
    that outcome path.
2. **Respect "review loop stopped".** When the review mini-loop is
    disabled (``t3 loop disable review --emergency`` — a durable DB ``LoopState`` hold),
    no review-intent signal is queued — the discovery stratum reads that state
    from :func:`teatree.loop.loop_state_db.loop_held_in_db`.
3. **Dedup against the factory's own reaction.** A reaction the admin's or the
    bot's identity already holds is never re-added, a colleague's identical emoji
    does not count: the one reaction wire function reads the message's live
    reactions before any ``reactions.add``, and :func:`reaction_claim_recorded`
    reads the :class:`OutboundClaim` ledger.
4. **Idempotent — no per-tick re-fire.** Every reaction the loop does post
    is recorded in the :class:`OutboundClaim` ``SLACK_REACTION`` ledger,
    keyed on ``(channel, ts, emoji)``, so a second tick finds the claim
    already recorded and skips.

Both strata live in leaves below :mod:`teatree.loop.scanners` — the discovery
primitives (``filter_review_intent_signals`` / ``reaction_claim_recorded`` /
``record_reaction_claim`` / ``review_loop_enabled``) in
:mod:`teatree.loop.review_claim_signals`, the outcome primitive
(``emit_review_done_reactions``) in :mod:`teatree.loop.review_done_reactions` —
so a scanner reaches either without an up-edge into this orchestration-top
module. This module is the named chokepoint the discipline above is documented
on, and re-exports both strata for the orchestration call sites.
"""

from teatree.loop.review_claim_signals import (
    filter_review_intent_signals,
    reaction_claim_recorded,
    record_reaction_claim,
    review_loop_enabled,
)
from teatree.loop.review_done_reactions import emit_review_done_reactions

__all__ = [
    "emit_review_done_reactions",
    "filter_review_intent_signals",
    "reaction_claim_recorded",
    "record_reaction_claim",
    "review_loop_enabled",
]
