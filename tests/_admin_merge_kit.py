"""A merge card already recorded, and an admin's answer to it, recorded the way the Slack answer path records it."""

from teatree.core.answering.appliers import apply_answered
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import DeferredQuestion
from teatree.core.models.deferred_question import DeferredQuestionAudit
from teatree.merge_gates.merge_ask import HOLD, MERGE, TARGET_KEY
from teatree.ops.models import Operator
from teatree.ops.models.operator import OperatorRole
from teatree.types import AdminCardKind

ADMIN_SLACK = "slack:U-ADMIN"


def list_colleagues(logins: list[str]) -> None:
    stale = Operator.objects.filter(role=OperatorRole.ADMIN, holds_merge_pool=False).exclude(gitlab_handle__in=logins)
    stale.update(role=OperatorRole.COLLABORATOR)
    for login in logins:
        Operator.objects.update_or_create(gitlab_handle=login, defaults={"role": OperatorRole.ADMIN})


def merge_cards() -> list[DeferredQuestion]:
    rows = DeferredQuestion.objects.filter(dedupe_marker__startswith=AdminCardKind.MERGE_ASK)
    return list(rows.exclude(dedupe_marker__endswith=":why").order_by("pk"))


def recorded_merge_card(url: str, *, slug: str, pr_id: int, head: str, title: str) -> DeferredQuestion:
    card = QuestionCard(
        decision=AdminDecision.IRREVERSIBLE,
        checked=("The review and the critic passed at this head.",),
        blocker="A merge needs an admin's yes.",
        why="Nothing is merged until an admin says so.",
        options=(
            CardOption(MERGE, "I approve and merge it in your name.", recommended=True),
            CardOption(HOLD, "It stays open."),
        ),
        about=CardSubject.merge_request(url, title, head=head),
    )
    row = DeferredQuestion.record(
        "May I merge this merge request?", dedupe_marker=f"{AdminCardKind.MERGE_ASK}{pr_id}-{head[:8]}", card=card
    )
    row.evidence |= {TARGET_KEY: {"url": url, "slug": slug, "pr_id": pr_id, "head": head.lower(), "title": title}}
    row.save(update_fields=["evidence"])
    return row


def answer_merge_card(card: DeferredQuestion, answer: str = "merge", *, admin: str = ADMIN_SLACK) -> None:
    answered = card.apply_answer(answer, resolved_via=DeferredQuestion.ResolvedVia.SLACK)
    DeferredQuestionAudit.objects.create(question=answered, action="answered", answer_text=answer, resolver_id=admin)
    assert apply_answered(question_ids=[card.pk]) == 1
