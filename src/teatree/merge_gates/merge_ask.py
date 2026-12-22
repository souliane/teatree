"""An admin's answer to a merge card already recorded; the admin who answers merge is the approver."""

from django.db.models import QuerySet

from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import QuestionCard, match_action_option
from teatree.core.models.acting_admin import acting_admin_for
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.live_post_approval import canonical_mr_scope
from teatree.core.models.on_behalf_approval import OnBehalfApproval, canonical_on_behalf_target
from teatree.types import AdminCardKind

MERGE, HOLD = "merge", "hold"
TARGET_KEY = "merge_ask_target"
_WHY = ":why"


def _why_card(target: dict[str, str]) -> QuestionCard:
    return QuestionCard(
        decision=AdminDecision.IRREVERSIBLE,
        checked=("The review and the critic passed at this head.",),
        blocker="A merge needs an admin's yes.",
        why="It stays unmerged at this head.",
        options=(),
        about=CardSubject.merge_request(target["url"], target["title"], head=target["head"]),
    )


def _choice(row: DeferredQuestion) -> str:
    option = match_action_option(row.options_json, row.answer_text) if row.answered_by_an_admin else None
    return option.label if option else ""


def _cards() -> QuerySet[DeferredQuestion]:
    """The merge cards, cards asked again included, the hold's follow-up question left out."""
    rows = DeferredQuestion.objects.filter(dedupe_marker__startswith=AdminCardKind.MERGE_ASK)
    rows = rows.exclude(dedupe_marker__endswith=_WHY)
    return rows.order_by("-pk")


def admin_answer_at(slug: str, pr_id: int, head: str) -> str:
    """The admin whose applied merge answer is on the newest card for this merge request at *head*, or ``""``."""
    target = f"evidence__{TARGET_KEY}"
    at_head = _cards().filter(**{f"{target}__pr_id": pr_id, f"{target}__head": head.lower()})
    row = next((row for row in at_head if _scope(row.evidence[TARGET_KEY]["slug"], pr_id) == _scope(slug, pr_id)), None)
    if row is None or row.applied_at is None or _choice(row) != MERGE:
        return ""
    return acting_admin_for(row)


def _scope(slug: str, pr_id: int) -> str:
    return canonical_mr_scope(f"{slug}!{pr_id}").casefold()


def apply_answer(row: DeferredQuestion) -> bool:
    """Merge records the admin who answered as the approver; hold asks why; a reply naming no option asks again."""
    target = row.evidence.get(TARGET_KEY)
    if not row.answered_by_an_admin or not target:
        return row.answered_by_an_admin
    choice = _choice(row)
    if choice == MERGE:
        if not (approver := acting_admin_for(row)):
            return False
        # The ask names no forge: its consent is a GitLab merge request's, which no GitHub approval spends.
        scope = canonical_on_behalf_target(f"{target['slug']}!{target['pr_id']}", forge="gitlab")
        OnBehalfApproval.record(scope, "approve", approver)
    elif choice == HOLD:
        DeferredQuestion.record(
            "What has to change before this merge request may be merged?",
            dedupe_marker=f"{row.dedupe_marker}{_WHY}",
            card=_why_card(target),
        )
    else:
        row.ask_again(TARGET_KEY)
    return True
