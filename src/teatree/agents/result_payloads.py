"""What each envelope channel must carry for its recorder to PERSIST something."""

from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from teatree.agents.result_schema import (
        AnswerEnvelope,
        ArticleSuggestion,
        DirectiveInterpretationEnvelope,
        ReviewVerdictEnvelope,
        SourceRead,
        TriageRecommendation,
    )


def suggestion_url(item: object) -> str:
    """The persistable source URL of one article suggestion, or ``""`` if absent."""
    if not isinstance(item, dict):
        return ""
    return str(cast("ArticleSuggestion", item).get("url") or "").strip()


def source_read_url(item: object) -> str:
    """The SOURCES url one ``source_reads`` row names, or ``""`` if absent."""
    if not isinstance(item, dict):
        return ""
    return str(cast("SourceRead", item).get("url") or "").strip()


def answer_text(answer: object) -> str:
    """The persistable reply text of an answer envelope, or ``""`` if absent."""
    if not isinstance(answer, dict):
        return ""
    return str(cast("AnswerEnvelope", answer).get("text") or "").strip()


def no_reply_reason(answer: object) -> str:
    """Why the coordinator chose to post nothing, or ``""`` when the answer is not a no-reply."""
    if not isinstance(answer, dict):
        return ""
    return str(cast("AnswerEnvelope", answer).get("no_reply") or "").strip()


type OpenItem = dict[str, object]


def unowned_open_items(items: object) -> list[OpenItem]:
    """The *items* entries that name no row carrying them yet."""
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict) and not str(item.get("id") or "").strip()]


def recommendation_issue_url(item: object) -> str:
    """The persistable issue URL of one triage recommendation, or ``""`` if absent."""
    if not isinstance(item, dict):
        return ""
    return str(cast("TriageRecommendation", item).get("issue_url") or "").strip()


def recommendation_persists(item: object) -> bool:
    """Whether one triage recommendation carries what the recorder actually PERSISTS."""
    from teatree.core.models.pending_triage_recommendation import VALID_TRIAGE_VERDICTS

    return bool(recommendation_issue_url(item)) and triage_verdict(item) in VALID_TRIAGE_VERDICTS


def triage_verdict(item: object) -> str:
    """The verdict one triage recommendation names, stripped and lower-cased; ``""`` for none."""
    if not isinstance(item, dict):
        return ""
    return str(cast("TriageRecommendation", item).get("verdict") or "").strip().lower()


def interpretation_carries_payload(envelope: object) -> bool:
    """Whether a directive-interpretation envelope carries something the recorder persists."""
    if not isinstance(envelope, dict):
        return False
    typed = cast("DirectiveInterpretationEnvelope", envelope)
    sketch = typed.get("sketch")
    if isinstance(sketch, dict) and sketch:
        return True
    questions = typed.get("clarifying_questions")
    return isinstance(questions, list) and any(str(q).strip() for q in questions)


def verdict_carries_payload(envelope: object) -> bool:
    """Whether a review-verdict envelope names a verdict the recorder can persist."""
    from teatree.core.models.review_verdict import ReviewVerdict

    if not isinstance(envelope, dict):
        return False
    verdict = str(cast("ReviewVerdictEnvelope", envelope).get("verdict") or "").strip().lower()
    return verdict in {choice.value for choice in ReviewVerdict.Verdict}
