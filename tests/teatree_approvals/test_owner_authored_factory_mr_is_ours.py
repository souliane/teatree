"""The owner's own merge request in a factory repository is ours to look after; a colleague's is still theirs."""

from unittest.mock import patch

from django.test import TestCase

from teatree.approvals.owner_approval import a_persons_factory_mr

BILLINGAPI_MR = "https://gitlab.com/example-group/tooling/billingapi/-/merge_requests/5"


class TestWhoseFactoryMergeRequestIsAPersons(TestCase):
    def setUp(self) -> None:
        # The owner's handles are derived from the operator registry, never a stored setting.
        self.enterContext(patch("teatree.core.self_forge_identities._configured_aliases", return_value=("the-owner",)))
        self.enterContext(
            patch("teatree.core.self_forge_identities.declared_identities_for_url", return_value=("factory-bot",))
        )

    def test_the_owners_merge_request_is_not_a_persons(self) -> None:
        assert a_persons_factory_mr(BILLINGAPI_MR, "The-Owner") is False

    def test_a_colleagues_merge_request_is_a_persons(self) -> None:
        assert a_persons_factory_mr(BILLINGAPI_MR, "a-colleague") is True
