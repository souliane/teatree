"""The ``PHASE: ticket_assessing`` brief: the facts the check was given, fenced as data, then what to RETURN.

The check runs shell-denied, with no web, and never acts: it reads the facts the factory gathered
(``ticket_assessment_facts``), may read files only in the ticket's checkout (``checkout_read_jail``), and hands one
``ticket_assessment`` back through the result envelope; ``ticket_assessment.record_returned`` stores it.
"""

import json
from collections.abc import Mapping
from typing import cast

from teatree.core.intake.ticket_assessment import COMPLETION_INSTRUCTIONS, assessment_request_for, requested_peers
from teatree.core.intake.ticket_assessment_facts import (
    PEERS_KEY,
    AssessmentFacts,
    OtherTicketFact,
    fenced_facts,
    fenced_peers,
)
from teatree.core.intake.untrusted_fence import verbatim_fencing
from teatree.core.modelkit.question_card import JARGON_RULE
from teatree.core.models import Task
from teatree.core.models.ticket_wanted_record import VERDICTS

_GUIDE: tuple[str, ...] = (
    "Answer four questions about this ticket before an admin is asked to start or carry on its work:",
    "does it still make sense, what is already done, what is missing, and what outside it holds it up.",
    "Read the issue, its comments and labels, the merge requests that mention it (by anyone, in any repository,",
    "open and merged; `closes` says which carry a closing reference) and the linked issues below. Where the",
    "ticket has a checkout you may read its files; you can read nothing else and fetch nothing from the web.",
    COMPLETION_INSTRUCTIONS,
    "A label or comment saying it is blocked, or a link to an open issue it is blocked",
    "by, is something outside the ticket holding it up. A branch of the ticket that holds commits the default",
    "branch lacks means the work is mostly done there: say in done what it holds and since when, and in missing",
    "what is still left.",
)
_RETURN: tuple[str, ...] = (
    "",
    "RETURN, in your final JSON result, one `ticket_assessment` object (you have no shell and change nothing):",
    '  "ticket_assessment": {"verdict": "<one of the verdicts below>", "target": "<other ticket id or empty>",',
    '    "reason": "<one sentence>", "still_needed": "<yes, no or partly, and why, one sentence>",',
    '    "done": ["<what is already done, naming the merge request in words>"], "missing": ["<what is left>"],',
    '    "blockers": ["<what outside the ticket holds it up>"], "could_not_check": ["<what you could not read>"],',
    '    "evidence": ["<short facts you relied on>"]}',
    f"Verdicts: {', '.join(VERDICTS)}. WORK: start it.",
    "BLOCKED: something outside the ticket holds it up. WAIT_FOR: another ticket must land first.",
    "For DUPLICATE_OF, CONSOLIDATE_INTO and WAIT_FOR, name the other in-flight ticket's id in target.",
    "UNKNOWN: an answer from a person is needed first. Write plain English: no ids, paths, commands or # numbers.",
    JARGON_RULE,
)


def ticket_assessing_phase_lines(task: Task) -> tuple[str, ...]:
    """The ``PHASE: ticket_assessing`` block: the guide, the fenced facts, then the return contract."""
    lines = ["", "PHASE: ticket_assessing", *_GUIDE]
    given = given_facts(assessment_request_for(task))
    if not given:
        lines.append("No facts are bound to this run; return verdict UNKNOWN and say so in could_not_check.")
        return (*lines, *_RETURN)
    return (*lines, *given, *_RETURN)


def fact_addresses(facts: AssessmentFacts, peers: list[OtherTicketFact]) -> list[str]:
    """The forge address of every issue and merge request the facts and the in-flight tickets carry."""
    return [
        facts["issue"]["url"],
        *(issue["url"] for issue in facts["linked_issues"]),
        *(request["url"] for request in (*facts["related_merge_requests"], *facts["ticket"]["own_merge_requests"])),
        *(peer["issue_url"] for peer in peers),
        *(request["url"] for peer in peers for request in peer["merge_requests"]),
    ]


def given_facts(request: Mapping[str, object]) -> tuple[str, ...]:
    """The facts bound to a check as its run reads them, people's text fenced; empty when none are bound."""
    facts = request.get("facts")
    if not isinstance(facts, dict):
        return ()
    fencing = verbatim_fencing()
    shown = {
        **fenced_facts(cast("AssessmentFacts", facts), fencing.fence),
        PEERS_KEY: fenced_peers(requested_peers(request), fencing.fence),
    }
    return (fencing.standing_line, "FACTS", json.dumps(shown, indent=1, ensure_ascii=False))


__all__ = ["given_facts", "ticket_assessing_phase_lines"]
