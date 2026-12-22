"""What an agent does in each phase, in the words a person reads on the dashboard."""

from collections.abc import Mapping
from types import MappingProxyType

PHASE_WORDS: Mapping[str, str] = MappingProxyType(
    {
        "answering": "Answering a question",
        "architectural_review": "Reviewing the whole codebase",
        "backlog_sweep": "Tidying the backlog",
        "bughunt": "Looking for bugs",
        "coding": "Writing the code",
        "coordinating": "Answering messages",
        "critic_reviewing": "Last check before the merge",
        "debugging": "Fixing a problem",
        "directive_interpreting": "Reading a standing order",
        "docs_refresh": "Updating the documentation",
        "dogfood_smoke": "Checking its own setup",
        "e2e": "Testing in the browser",
        "e2e_reviewing": "Reviewing the browser tests",
        "escalation_composing": "Writing a question for you",
        "evals": "Testing the agents",
        "planning": "Planning",
        "requesting_review": "Asking for a review",
        "restating": "Reading the request",
        "retro": "Noting what was learned",
        "reviewing": "Reviewing the code",
        "scanning_news": "Reading the news",
        "scoping": "Working out what to do",
        "shipping": "Opening the pull request",
        "short_describe": "Writing a short title",
        "testing": "Testing",
        "ticket_assessing": "Checking a ticket before it starts",
        "triage_assessing": "Sorting new tickets",
    }
)


def phase_words(phase: str) -> str:
    """*phase* as a person reads it; a phase with no words of its own is its name with spaces."""
    return PHASE_WORDS.get(phase) or phase.replace("_", " ").capitalize()


__all__ = ["PHASE_WORDS", "phase_words"]
