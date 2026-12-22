"""A merge card already recorded stays answerable: the admin who answers merge is the approver at that head."""

from unittest.mock import patch

from django.test import TestCase

from teatree.approvals import admin_merge_approval
from teatree.core.answering.appliers import APPLY_FAILED_AUDIT_ACTION, apply_answered
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.on_behalf_approval import OnBehalfApproval
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest
from tests._admin_merge_kit import answer_merge_card, merge_cards, recorded_merge_card
from tests._fake_gitlab_merge_request import FakeMergeRequest

URL = "https://gitlab.com/example-group/tooling/example-factory/-/merge_requests/957"
SLUG, HEAD = "example-group/tooling/example-factory", "a" * 40
ADMIN = "slack:U-ADMIN-B"


def _card(head: str = HEAD) -> DeferredQuestion:
    return recorded_merge_card(URL, slug=SLUG, pr_id=957, head=head, title="One factory merge request")


def _approver(head: str = HEAD) -> str:
    return admin_merge_approval.admin_approval_at_head(SLUG, 957, head)


class TestARecordedMergeCard(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(GitLabMergeRequest, "for_url", side_effect=FakeMergeRequest))

    def test_merge_records_the_admin_who_answered_as_the_approver_at_that_head_only(self) -> None:
        answer_merge_card(_card(), admin=ADMIN)

        assert OnBehalfApproval.objects.get(action="approve").approver_id == ADMIN
        assert _approver() == ADMIN
        assert not _approver("b" * 40)

    def test_hold_approves_nothing_and_asks_why_on_a_second_card(self) -> None:
        answer_merge_card(_card(), "hold", admin=ADMIN)

        why = DeferredQuestion.objects.get(dedupe_marker__endswith=":why")
        assert why.is_pending
        assert not why.options_json
        assert why.evidence["why"] == "It stays unmerged at this head."
        assert not _approver()
        assert not OnBehalfApproval.objects.exists()

    def test_a_reply_that_names_no_option_approves_nothing_and_asks_again(self) -> None:
        asked = _card()

        answer_merge_card(asked, "yes", admin=ADMIN)

        [again] = [row for row in merge_cards() if row.is_pending]
        assert again.pk != asked.pk
        assert again.options_json == asked.options_json
        assert not OnBehalfApproval.objects.exists()
        answer_merge_card(again, "merge", admin=ADMIN)
        assert _approver() == ADMIN

    def test_merge_without_a_known_approver_records_no_approval(self) -> None:
        row = _card().apply_answer("merge", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        assert row is not None

        unknown = apply_answered(question_ids=[row.pk])
        DeferredQuestionAudit.objects.create(question=row, action="answered", answer_text="merge", resolver_id="")
        blank = apply_answered(question_ids=[row.pk])

        assert (unknown, blank) == (0, 0)
        assert not OnBehalfApproval.objects.exists()
        assert not DeferredQuestionAudit.objects.filter(action=APPLY_FAILED_AUDIT_ACTION).exists()
        assert not _approver()
