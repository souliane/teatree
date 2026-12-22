"""On the default overlay the owner is the admin who holds the merge pool; every active admin stays an independent reviewer."""

import os
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.cli.doctor.checks_identity_wiring import _reviewer_admission_fault
from teatree.config import get_effective_settings
from teatree.core.authoring_credential import approver_identities
from teatree.core.models.reviewer_identity import is_independent_reviewer_identity
from teatree.core.self_forge_identities import ExternalIssueRefusedError, require_self_authored_issue
from teatree.deployment_mode import MODE_SETTING
from teatree.loop.scanner_factory_config import _user_identity_aliases_for_overlay
from teatree.ops.models import Operator
from teatree.seam_default.credentials import FACTORY_OVERLAY


class TestTheOwnerIsTheMergePoolHolder(TestCase):
    def setUp(self) -> None:
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle="a-second-admin", role="admin", slack_id="U0SECOND")
        Operator.objects.create(gitlab_handle="the-owner", role="admin", slack_id="U0OWNER", holds_merge_pool=True)
        Operator.objects.create(gitlab_handle="a-colleague", role="collaborator", slack_id="U0COLLEAGUE")
        Operator.objects.create(gitlab_handle="a-viewer", role="collaborator", slack_id="U0VIEWER")
        Operator.objects.create(gitlab_handle="gone-admin", role="admin", slack_id="U0GONE", active=False)

    def test_beside_a_second_admin_the_owner_aliases_are_the_holder_alone(self) -> None:
        assert get_effective_settings(FACTORY_OVERLAY).user_identity_aliases == ["the-owner"]
        assert _user_identity_aliases_for_overlay(FACTORY_OVERLAY) == ("the-owner",)

    def test_with_no_holder_nobody_is_the_owner(self) -> None:
        Operator.objects.update(holds_merge_pool=False)

        assert get_effective_settings(FACTORY_OVERLAY).user_identity_aliases == []

    def test_an_active_admin_who_does_not_hold_the_pool_owns_their_gitlab_issue(self) -> None:
        url = "https://gitlab.com/example-group/tooling/billingapi/-/issues/11"
        host = MagicMock()
        host.current_user.return_value = "factory-bot"
        issue = {"author": {"username": "A-Second-Admin"}}
        host.get_issue.return_value = issue

        assert require_self_authored_issue(host=host, issue_url=url) == issue
        assert get_effective_settings(FACTORY_OVERLAY).user_identity_aliases == ["the-owner"]

    def test_a_registry_login_proves_neither_inactive_admins_nor_other_forge_authors(self) -> None:
        gitlab_issue = "https://gitlab.com/example-group/tooling/billingapi/-/issues/11"
        github_issue = "https://github.com/acme/billingapi/issues/11"
        host = MagicMock()
        host.current_user.return_value = "factory-bot"

        for author, url in (
            ("gone-admin", gitlab_issue),
            ("a-colleague", gitlab_issue),
            ("a-second-admin", github_issue),
        ):
            host.get_issue.return_value = {"author": {"username": author}}
            with self.subTest(author=author, url=url), pytest.raises(ExternalIssueRefusedError, match=author):
                require_self_authored_issue(host=host, issue_url=url)

    def test_every_active_admin_is_an_independent_reviewer_and_no_one_else_is(self) -> None:
        handles = ("the-owner", "a-second-admin", "a-colleague", "a-viewer", "gone-admin")

        admitted = {handle: is_independent_reviewer_identity(handle) for handle in handles}

        assert admitted == {
            "the-owner": True,
            "a-second-admin": True,
            "a-colleague": False,
            "a-viewer": False,
            "gone-admin": False,
        }


class TestInPersonalModeTheOwnerNeedsNoMergePool(TestCase):
    def setUp(self) -> None:
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle="a-colleague", role="collaborator", slack_id="U0COLLEAGUE")
        Operator.objects.create(gitlab_handle="gone-admin", role="admin", slack_id="U0GONE", active=False)
        self.enterContext(patch.dict(os.environ, {MODE_SETTING: "personal"}))

    def _aliases(self, *admins: tuple[str, bool]) -> list[str]:
        for handle, holds_merge_pool in admins:
            Operator.objects.create(
                gitlab_handle=handle, role="admin", slack_id=f"U0{handle}", holds_merge_pool=holds_merge_pool
            )
        return get_effective_settings(FACTORY_OVERLAY).user_identity_aliases

    def test_the_only_admin_is_the_owner(self) -> None:
        assert self._aliases(("the-owner", False)) == ["the-owner"]

    def test_the_pool_holder_comes_first_and_every_other_admin_follows(self) -> None:
        assert self._aliases(("a-second-admin", False), ("the-owner", True)) == ["the-owner", "a-second-admin"]

    def test_several_admins_and_no_holder_name_nobody(self) -> None:
        assert self._aliases(("a-second-admin", False), ("the-owner", False)) == []

    def test_no_admin_names_nobody(self) -> None:
        assert self._aliases() == []


class TestTheOtherReviewerSeamsReadTheSameAdmittedSet(TestCase):
    def setUp(self) -> None:
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle="an-admin", role="admin", slack_id="U0ADMIN")

    def test_an_admin_holding_no_pool_still_satisfies_the_doctor_s_reviewer_check(self) -> None:
        assert get_effective_settings(FACTORY_OVERLAY).user_identity_aliases == []
        assert _reviewer_admission_fault() is None

    def test_the_approvers_of_the_factory_s_own_merge_requests_are_the_admins(self) -> None:
        assert approver_identities() == {"an-admin"}
