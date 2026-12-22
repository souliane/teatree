"""A merge and an on-behalf post record the signed-in person who triggered them, the way an answer does."""

from django.contrib.auth import get_user_model
from django.test import TestCase

from teatree.core.models import OnBehalfApproval, OnBehalfAudit, OperatorIdentity
from teatree.core.models.operator_identity import verified_identity
from tests.factories import MergeAuditFactory


def _register(username: str, slack_id: str) -> None:
    user = get_user_model().objects.create(username=username)
    OperatorIdentity.objects.create(user=user, platform="gitlab", handle=username)
    OperatorIdentity.objects.create(user=user, platform="slack", handle=slack_id)


def _on_behalf_audit() -> OnBehalfAudit:
    approval = OnBehalfApproval.objects.create(target="acme/widgets!7", action="approve", approver_id="gitlab:amy")
    return OnBehalfAudit.objects.create(
        approval=approval, target=approval.target, action=approval.action, approver_id=approval.approver_id
    )


class TestAnAuditNamesThePersonWhoActed(TestCase):
    def test_a_call_signed_in_through_any_sign_in_leaves_the_person_s_forge_key_on_both_audits(self) -> None:
        _register("amy", "U0AMY")

        with verified_identity("slack:U0AMY"):
            merge, post = MergeAuditFactory(), _on_behalf_audit()

        assert (merge.person, post.person) == ("gitlab:amy", "gitlab:amy")

    def test_a_merge_or_post_made_with_no_sign_in_or_by_nobody_registered_names_nobody(self) -> None:
        _register("amy", "U0AMY")
        unsigned = (MergeAuditFactory(), _on_behalf_audit())

        with verified_identity("slack:U0STRANGER"):
            unregistered = (MergeAuditFactory(), _on_behalf_audit())

        assert [audit.person for audit in (*unsigned, *unregistered)] == ["", "", "", ""]
