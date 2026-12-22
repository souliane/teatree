"""The ``ticket_wanted`` kind of the shared judge: is this ticket's work still needed, when work starts with no card.

A card that asks to start or carry on a ticket's work is preceded by the ``ticket_assessing`` agent run
(:mod:`teatree.core.intake.ticket_assessment`). This in-process turn decides at provision only when no check is stored
for the ticket's current facts, as for a ticket an admin's standing yes started. It reads the same facts as the
check (the issue with its labels and comments, the merge requests by anyone that mention it, linked issues) plus the
other in-flight tickets, and stores its verdict under the same key, so neither runs again on unchanged facts.
Every text people wrote reaches the turn fenced as data, and its verdict holds work back only once code confirms
the claim against structured facts (:func:`~teatree.core.intake.ticket_assessment.claim_confirmed`).
"""

import json
import logging
from collections.abc import Callable, Mapping
from typing import TypedDict

from teatree.agents.decision import Kind, Writer
from teatree.agents.decision_context import written_by
from teatree.agents.judge import UNKNOWN, Ask, FactsVerdict, Question, facts_question, judge
from teatree.agents.one_shot import OneShotError
from teatree.agents.ticket_assessing_phase_block import fact_addresses
from teatree.core.intake.ticket_assessment import COMPLETION_INSTRUCTIONS, record_checked_verdict
from teatree.core.intake.ticket_assessment_facts import (
    AssessmentFacts,
    OtherTicketFact,
    assessment_facts,
    facts_key,
    fenced_facts,
    fenced_peers,
    in_flight_ticket_facts,
)
from teatree.core.intake.untrusted_fence import verbatim_fencing
from teatree.core.models import LandscapeArtifact, Ticket
from teatree.core.models.ticket_wanted_record import VERDICTS, WantedVerdict, stored_verdict

logger = logging.getLogger(__name__)

KIND = Kind.TICKET_WANTED
INSTRUCTIONS = (
    "Decide, before any work starts, whether the ticket's work is still needed. "
    f"{COMPLETION_INSTRUCTIONS} "
    "SUPERSEDED or DEPRECATED: the issue is closed, rewritten or replaced, or no longer asked for. "
    "DUPLICATE_OF <ticket>: another in-flight ticket is the same work. "
    "CONSOLIDATE_INTO <ticket>: another in-flight ticket covers a near-duplicate and should absorb this one. "
    "WAIT_FOR <ticket>: another in-flight ticket changes the same files or concept, so running both would conflict. "
    "BLOCKED: a label, a comment or an open linked issue says something outside the ticket holds it up. "
    "A branch of the ticket holding commits the default branch lacks is work already done, not yet merged. "
    "WORK: none of these. UNKNOWN: the facts do not let you decide. "
    "Name the other ticket's id as target for DUPLICATE_OF, CONSOLIDATE_INTO and WAIT_FOR."
)


class WantedFacts(TypedDict):
    ticket: AssessmentFacts
    intake_landscape: str
    other_in_flight_tickets: list[OtherTicketFact]


def wanted_facts(ticket: Ticket, facts: AssessmentFacts, fence: Callable[[str, str], str]) -> WantedFacts:
    """The brief's facts: the check's facts, the intake survey and the in-flight tickets, people's text fenced."""
    landscape = LandscapeArtifact.latest_for(ticket)
    survey = json.dumps(landscape.survey, default=str) if landscape is not None else "{}"
    return WantedFacts(
        ticket=fenced_facts(facts, fence),
        intake_landscape=fence("intake survey", survey),
        other_in_flight_tickets=fenced_peers(in_flight_ticket_facts(ticket), fence),
    )


def wanted_question(brief: Mapping[str, object], *, writer: Writer, standing_line: str = "") -> Question[FactsVerdict]:
    instructions = f"{INSTRUCTIONS} {standing_line}".strip()
    return facts_question(KIND, brief, VERDICTS, instructions=instructions, writer=writer)


def decide(ticket: Ticket, *, ask: Ask | None = None) -> WantedVerdict:
    """The ticket's verdict: the stored one while its own facts stand, else one judge turn, recorded either way."""
    facts = assessment_facts(ticket)
    key = facts_key(facts)
    stored = stored_verdict(ticket)
    if stored is not None and stored.key == key:
        return stored
    fencing = verbatim_fencing()
    brief = wanted_facts(ticket, facts, fencing.fence)
    writer = written_by(repositories=fact_addresses(facts, brief["other_in_flight_tickets"]))
    question = wanted_question(brief, writer=writer, standing_line=fencing.standing_line)
    try:
        judgement = judge(question, ask=ask).value
    except Exception as failed:
        logger.warning("%s judge turn failed: %s", KIND, type(failed).__name__, exc_info=True)
        cause = str(failed) if isinstance(failed, OneShotError) else type(failed).__name__
        judgement = FactsVerdict(verdict=UNKNOWN, error=f"turn failed: {cause}")
    verdict = WantedVerdict(
        verdict=judgement.verdict,
        target=judgement.target,
        reason=judgement.reason or judgement.error,
        evidence=judgement.evidence,
        key=key,
        unchecked=tuple(facts["unchecked"]),
        failed=bool(judgement.error),
    )
    return record_checked_verdict(ticket, verdict, facts, brief["other_in_flight_tickets"])


__all__ = ["INSTRUCTIONS", "KIND", "decide", "wanted_facts", "wanted_question"]
