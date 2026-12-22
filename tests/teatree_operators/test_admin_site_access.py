"""Only an active admin's user may use the admin site and the dashboard; every operator stays an approved operator."""

from io import StringIO

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from teatree.core.models import ConfigSetting, OperatorIdentity
from teatree.core.operator_auth.dashboard_roles import DashRole, dashboard_role_of
from teatree.operators.operator_link import invite
from teatree.ops.models import Operator
from teatree.ops.models.operator import OperatorRoleError


def _flags(handle: str) -> tuple[bool, bool]:
    user = Operator.objects.get(gitlab_handle=handle).user
    assert user is not None
    user.refresh_from_db()
    return user.is_staff, user.is_superuser


class AdminSiteAccessTestCase(TestCase):
    def setUp(self) -> None:
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle="boss", role="admin", slack_id="U0BOSS", holds_merge_pool=True)
        Operator.objects.create(gitlab_handle="amy", slack_id="U0AMY")
        invite("boss")
        invite("amy")


class TestInvite(AdminSiteAccessTestCase):
    def test_an_invited_operator_is_an_approved_operator_without_admin_site_access(self) -> None:
        assert _flags("amy") == (False, True)

    def test_an_invited_admin_may_use_the_admin_site(self) -> None:
        assert _flags("boss") == (True, True)

    def test_a_repeated_invite_takes_back_a_staff_flag_given_before(self) -> None:
        user = Operator.objects.get(gitlab_handle="amy").user
        get_user_model().objects.filter(pk=user.pk).update(is_staff=True)

        invite("amy")

        assert _flags("amy") == (False, True)


class TestOnlyAnAdminOfTheOneRoleRuleAuthorizes(AdminSiteAccessTestCase):
    def test_an_invited_collaborator_may_not_authorize_and_an_invited_admin_may(self) -> None:
        assert [OperatorIdentity.objects.may_authorize(key) for key in ("slack:U0AMY", "slack:U0BOSS")] == [False, True]

    def test_a_registry_admin_who_was_never_invited_may_authorize(self) -> None:
        carl = get_user_model().objects.create_user("carl")
        OperatorIdentity.objects.create(user=carl, platform="slack", handle="U0CARL")
        Operator.objects.create(gitlab_handle="carl", role="admin", slack_id="U0CARL", user=carl)

        assert OperatorIdentity.objects.may_authorize("slack:U0CARL")


class TestTheDeployedOwnerStaysAnAdmin(TestCase):
    def test_the_superuser_a_deployment_creates_is_an_admin_through_the_one_home_and_a_plain_user_is_not(
        self,
    ) -> None:
        owner = get_user_model().objects.create_superuser("admin", email="", password=None)
        plain = get_user_model().objects.create_user("plain")
        OperatorIdentity.objects.create(user=owner, platform="slack", handle="U0OWNER")
        OperatorIdentity.objects.create(user=plain, platform="slack", handle="U0PLAIN")

        assert (dashboard_role_of(owner), dashboard_role_of(plain)) == (DashRole.ADMIN, None)
        assert [OperatorIdentity.objects.may_authorize(key) for key in ("slack:U0OWNER", "slack:U0PLAIN")] == [
            True,
            False,
        ]


class TestASignedInOperator(AdminSiteAccessTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client.force_login(Operator.objects.get(gitlab_handle="amy").user)

    def test_opens_no_admin_page_and_no_admin_page_of_the_dashboard(self) -> None:
        assert self.client.get(reverse("admin:index")).status_code == 302
        assert self.client.get(reverse("dash:settings")).status_code == 403

    def test_changes_no_identity_of_an_admins_user(self) -> None:
        boss = Operator.objects.get(gitlab_handle="boss").user
        before = sorted(OperatorIdentity.objects.filter(user=boss).values_list("platform", "handle", "external_id"))
        assert self.client.get(reverse("admin:auth_user_change", args=[boss.pk])).status_code == 302

        self.client.post(
            reverse("admin:auth_user_change", args=[boss.pk]),
            {
                "username": boss.get_username(),
                "operatoridentity_set-TOTAL_FORMS": "1",
                "operatoridentity_set-INITIAL_FORMS": "0",
                "operatoridentity_set-0-platform": "gitlab",
                "operatoridentity_set-0-handle": "amy-again",
                "operatoridentity_set-0-external_id": "4242",
            },
        )

        after = sorted(OperatorIdentity.objects.filter(user=boss).values_list("platform", "handle", "external_id"))
        assert after == before

    def test_sets_no_slack_owner_id(self) -> None:
        self.client.post(
            reverse("admin:core_configsetting_add"), {"scope": "", "key": "slack_user_id", "value": '"U0AMY"'}
        )

        assert not ConfigSetting.objects.filter(key="slack_user_id").exists()


class TestARoleChange(AdminSiteAccessTestCase):
    def test_a_promoted_operator_may_use_the_admin_site_and_a_demoted_one_no_longer(self) -> None:
        Operator.objects.set_role("amy", "admin", by="boss", where="test")
        assert _flags("amy") == (True, True)

        Operator.objects.set_role("amy", "collaborator", by="boss", where="test")
        assert _flags("amy") == (False, True)

    def test_the_merge_pool_holder_keeps_the_role_and_the_access(self) -> None:
        Operator.objects.set_role("amy", "admin", by="boss", where="test")

        with pytest.raises(OperatorRoleError, match="merge pool"):
            Operator.objects.set_role("boss", "collaborator", by="amy", where="test")

        assert _flags("boss") == (True, True)

    def test_an_admin_cleared_on_the_page_loses_the_access(self) -> None:
        Operator.objects.set_role("amy", "admin", by="boss", where="test")
        self.client.force_login(Operator.objects.get(gitlab_handle="boss").user)
        row = Operator.objects.get(gitlab_handle="amy")

        self.client.post(
            reverse("admin:ops_operator_change", args=[row.pk]),
            {"gitlab_handle": "amy", "slack_id": "U0AMY", "role": "admin", "team": "", "user": str(row.user_id)},
        )

        assert _flags("amy") == (False, True)

    def test_a_user_moved_off_an_admin_row_loses_the_access(self) -> None:
        row = Operator.objects.get(gitlab_handle="boss")
        previous = row.user
        row.user = get_user_model().objects.create_user("someone-else")
        row.save()

        previous.refresh_from_db()
        assert not previous.is_staff
        assert _flags("boss") == (True, False)


class TestADeletedRow(AdminSiteAccessTestCase):
    def test_a_deleted_admin_row_takes_the_access_from_its_user(self) -> None:
        user = Operator.objects.get(gitlab_handle="boss").user

        Operator.objects.get(gitlab_handle="boss").delete()

        user.refresh_from_db()
        assert (user.is_staff, user.is_superuser) == (False, True)

    def test_a_bulk_delete_takes_the_access_too(self) -> None:
        Operator.objects.set_role("amy", "admin", by="boss", where="test")
        user = Operator.objects.get(gitlab_handle="amy").user

        Operator.objects.filter(gitlab_handle="amy").delete()

        user.refresh_from_db()
        assert not user.is_staff


class TestTheCommandLineInvite(AdminSiteAccessTestCase):
    def test_the_command_line_invite_reports_no_staff_grant(self) -> None:
        Operator.objects.create(gitlab_handle="carl", slack_id="U0CARL")
        out = StringIO()
        call_command("operators", "invite", "carl", stdout=out)

        assert "staff" not in out.getvalue()
