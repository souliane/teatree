"""An agent's card asking to read or use a credential for its own work is answered by the admin's standing rule.

An admin's recorded rule that agents are given the access their work needs: a standing rule in force (``factory:``
words, or plain words confirmed as being for always, admitted through :mod:`teatree.agents.standing_rules`), or the
grant this instance's data records. Without either, the
card is asked as before. A card is settled only when its structure and its words both say so: a credentials decision,
no owner action, about the asking ticket's own issue or merge request, and a question that asks only to read, use or
access a credential, at most to read with it, with no send, post, write or change in its question or its options. Any
other card keeps the path it had. What the run then does answers to the session guard every run carries: it stops
a credential's own value sent out and a secret file printed, not a credential a command fetches and sends on.
"""

import re
from dataclasses import dataclass

from teatree.core.answering.grant_answer import OWNER_QUESTION_GATE
from teatree.core.asking.defaults import AGENTS_GET_CREDENTIALS
from teatree.core.asking.ladder import apply_rule
from teatree.core.modelkit.card_subject import SubjectKind
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models.directive import Directive
from teatree.core.models.owner_grant import OwnerGrant, canonical_subject
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.question_text import question_fingerprint
from teatree.core.models.ticket import Ticket

#: The subject an admin's standing rule on what agents are given is recorded under.
STANDING_RULE_SUBJECT = "rule:agents-get-what-their-work-needs"
_MARKER_PREFIX = "rule:agent-need:"
_OWN_WORK = frozenset({SubjectKind.ISSUE, SubjectKind.MERGE_REQUEST})
_AGENTS = r"(?:the\s+)?(?:coordinators?|agents?)"
#: The whole rule and nothing after it: who, are given anything, what they need, for their work.
_THE_WHOLE_RULE = re.compile(
    rf"\b{_AGENTS}(?:\s+(?:and|or)\s+{_AGENTS})?\s+(?:must|should|shall|are to|is to|have to|has to)\s+be\s+"
    r"(?:allowed|given|served)\s+(?:to\s+do\s+)?(?:anything|everything|whatever)(?:\s+(?:it|they)\s+needs?)?"
    r"(?:\s+(?:to\s+do|for)\s+(?:its|their)\s+(?:(?:legit|legitimate|own)\s+)?work)?\s*[.!]?\s*$",
    re.IGNORECASE,
)
_HEDGED = re.compile(r"\b(?:not|never|no|unless|except|but|only|just)\b|\?", re.IGNORECASE)
_ASKS = r"^(?:please\s+)?(?:may|can|could|should|shall)\s+(?:i|we)\s+"
_HOLDING_A_CREDENTIAL = r"(?:[\w.'!#/-]+\s+){0,5}?(?:credential|token|key|secret|password|login|variable)s?"
_READ_VERBS = r"(?:read|fetch|view|see|check|inspect|list|query|download|pull|clone|get|load|open)"
_FOR_OWN_WORK = (
    r"(?:for|on|of)\s+(?:(?:the|this|its|my|our)\s+)?(?:own\s+)?(?:issue|ticket|merge request|mr|pr|work|!\d+|#\d+)"
)
_PURPOSE = rf"(?:to\s+{_READ_VERBS}\b[\w\s.'!#/-]*|{_FOR_OWN_WORK}[\w\s.'!#/-]*)"
#: Read, use or access a credential (to read with it, or for its own work); or read something with one.
_ASKS_TO_READ_OR_USE = re.compile(
    rf"{_ASKS}(?:(?:read|use|access)\s+{_HOLDING_A_CREDENTIAL}(?:\s+{_PURPOSE})?"
    rf"|{_READ_VERBS}\s+[\w\s.'!#/-]*?\s+(?:with|using)\s+{_HOLDING_A_CREDENTIAL}(?:\s+{_FOR_OWN_WORK}[\w\s.'!#/-]*)?)"
    r"\s*\?$",
    re.IGNORECASE,
)
_JOINED = re.compile(r"\b(?:and|then|also|plus|or|but|after|before)\b|[,;:]", re.IGNORECASE)
_SENDS_OR_CHANGES = re.compile(
    r"\b(?:send|post|publish|paste|put|write|change|rotate|widen|create|delete|revoke|grant|share|upload|commit|push"
    r"|merge(?!\s+request)|approve|comment|reply|print|echo|export|expose|copy|move|set|replace|regenerate|mint|forward"
    r"|attach|embed|include|store|save|add|remove|edit|update|disclose)",
    re.IGNORECASE,
)


def states_the_standing_rule(text: str) -> bool:
    """Whether *text* ends on the whole rule, unhedged, that the coordinator or agents are given what they need."""
    return _HEDGED.search(text) is None and _THE_WHOLE_RULE.search(text.strip()) is not None


def asks_only_to_read_or_use(question: str, card: QuestionCard) -> bool:
    """Whether *question* asks only to read, use or access a credential, and nothing in it or its options more."""
    asked = question.strip()
    if _ASKS_TO_READ_OR_USE.search(asked) is None or _JOINED.search(asked) is not None:
        return False
    said = (asked, *(text for option in card.options for text in (option.label, option.description)))
    return not any(_SENDS_OR_CHANGES.search(text) for text in said)


@dataclass(frozen=True, slots=True)
class StandingRule:
    """Where the admin's words that agents are given what their work needs are recorded, and the words themselves."""

    record: str
    quote: str


def standing_rule() -> StandingRule | None:
    """The newest standing rule in force that agents are given what their work needs; else the recorded grant."""
    for directive in Directive.objects.in_force().order_by("-created_at", "-pk"):
        if states_the_standing_rule(directive.raw_text):
            return StandingRule(f"standing rule {directive.pk}", directive.raw_text)
    grant = OwnerGrant.objects.naming(OWNER_QUESTION_GATE, STANDING_RULE_SUBJECT)
    if grant is None or not states_the_standing_rule(grant.quote):
        return None
    return StandingRule(f"owner grant {grant.pk}", grant.quote)


def asks_for_own_work(card: QuestionCard, ticket: Ticket | None) -> bool:
    """Whether *card* asks for a credential or an access for the asking ticket's own issue or merge request."""
    about = card.about
    if card.decision is not AdminDecision.CREDENTIALS or card.action is not None or about is None or ticket is None:
        return False
    if about.kind not in _OWN_WORK or about.colleague or not about.url:
        return False
    own = {ticket.issue_url, *PullRequest.objects.filter(ticket=ticket).values_list("url", flat=True)}
    return canonical_subject(about.url) in {canonical_subject(url) for url in own if url}


def settle_need(question: str, card: QuestionCard, ticket: Ticket | None) -> str | None:
    """Answer *card* by the recorded standing rule on an audited row and say so; ``None`` leaves it to be asked."""
    if not (asks_for_own_work(card, ticket) and asks_only_to_read_or_use(question, card)):
        return None
    if (rule := standing_rule()) is None:
        return None
    apply_rule(
        question,
        marker=f"{_MARKER_PREFIX}{question_fingerprint(question)}",
        rule=AGENTS_GET_CREDENTIALS,
        about={"rule": rule.record},
    )
    return (
        f"Nobody is asked: {AGENTS_GET_CREDENTIALS.answer}. {AGENTS_GET_CREDENTIALS.rule} The admins said so "
        f'({rule.record}): "{rule.quote}". Use what your work needs and go on; if it does not exist, say so in '
        "your result."
    )
