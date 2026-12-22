"""A directive's words on an owner card: quoted when they fit, else linked to their page on the dashboard."""

from dataclasses import replace

from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import Directive
from teatree.core.operator_auth.dashboard_link import dashboard_link, dashboard_origin

FULL_WORDS = "the full words"


def with_directive_words(
    card: QuestionCard, question: str, words: str, directive: Directive
) -> tuple[QuestionCard, bool]:
    """*card* quoting *words*, else linking the directive's page; ``False`` when it can do neither."""
    quoted = card.with_quote(question, words)
    if quoted.quoted:
        return quoted, True
    if not dashboard_origin():
        return card, False
    return replace(card, links=(*card.links, (FULL_WORDS, dashboard_link("dash:directive", directive.pk)))), True
