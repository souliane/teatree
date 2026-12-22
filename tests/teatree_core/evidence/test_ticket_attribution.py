"""The merge request names who asked for it, who answered, who approved and who merged, one line each."""

from django.contrib.auth import get_user_model
from django.test import TestCase

from teatree.core.evidence.ticket_attribution import attribution_lines
from teatree.core.models import (
    DeferredQuestion,
    DeferredQuestionAudit,
    OnBehalfApproval,
    OnBehalfAudit,
    OperatorIdentity,
)
from teatree.core.models.operator_identity import verified_identity
from tests.factories import MergeAuditFactory, MergeClearFactory, TaskFactory, TicketFactory

_SLUG = "example-group/tooling/example-factory"


def _register(username: str, slack_id: str) -> None:
    user = get_user_model().objects.create(username=username)
    OperatorIdentity.objects.create(user=user, platform="gitlab", handle=username)
    OperatorIdentity.objects.create(user=user, platform="slack", handle=slack_id)


class TestWhoDidWhatOnAMergeRequest(TestCase):
    def test_every_step_names_the_person_who_took_it_and_an_unregistered_answerer_is_counted_apart(self) -> None:
        _register("bo", "U0BO")
        _register("amy", "U0AMY")
        ticket = TicketFactory(requested_by="slack:U0BO")
        question = DeferredQuestion.objects.create(question="which way?", parked_task=TaskFactory(ticket=ticket))
        with verified_identity("slack:U0BO"):
            DeferredQuestionAudit.objects.create(question=question, action="answered", resolver_id="slack:U0BO")
        with verified_identity("slack:U0STRANGER"):
            DeferredQuestionAudit.objects.create(question=question, action="answered", resolver_id="slack:U0STRANGER")
        approval = OnBehalfApproval.objects.create(target=f"{_SLUG}!7", action="approve", approver_id="gitlab:bo")
        with verified_identity("gitlab:amy"):
            OnBehalfAudit.objects.create(
                approval=approval, target=approval.target, action="approve", approver_id="gitlab:bo"
            )
            MergeAuditFactory(clear=MergeClearFactory(slug=_SLUG, pr_id=7), forge_account="factory-bot")

        assert attribution_lines(ticket, slug=_SLUG, number=7) == (
            "Requested by slack:U0BO",
            "Questions answered by gitlab:bo (1), no registered person (1)",
            "Approvals published for gitlab:amy (1)",
            "Merged by gitlab:amy (1) as factory-bot",
        )

    def test_a_merge_request_nobody_has_acted_on_has_no_lines(self) -> None:
        assert attribution_lines(None, slug=_SLUG, number=8) == ()
