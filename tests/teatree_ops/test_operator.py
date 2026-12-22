import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

from teatree.ops.models import Operator


class TestOperatorRegistry(TestCase):
    def setUp(self) -> None:
        Operator.objects.all().delete()

    def test_active_handles_list_the_owner_first_then_the_others_by_handle_and_skip_inactive_rows(self) -> None:
        Operator.objects.create(gitlab_handle="zed", role="collaborator")
        Operator.objects.create(gitlab_handle="Amy", role="collaborator")
        Operator.objects.create(gitlab_handle="gone", role="collaborator", active=False)
        Operator.objects.create(gitlab_handle="boss", role="admin")

        assert Operator.objects.active_handles() == ("boss", "Amy", "zed")

    def test_no_admin_and_no_merge_account_resolve_while_no_admin_is_active(self) -> None:
        Operator.objects.create(gitlab_handle="boss", role="admin", active=False, holds_merge_pool=True)
        Operator.objects.create(gitlab_handle="amy")

        assert Operator.objects.admin_handles() == ()
        assert Operator.objects.merge_account_handle() == ""

    def test_a_handle_is_unique_without_regard_to_case(self) -> None:
        Operator.objects.create(gitlab_handle="amy")

        with pytest.raises(IntegrityError), transaction.atomic():
            Operator.objects.create(gitlab_handle="AMY")

    def test_several_admins_are_active_together_but_only_one_row_holds_the_merge_pool(self) -> None:
        Operator.objects.create(gitlab_handle="boss", role="admin", holds_merge_pool=True)
        Operator.objects.create(gitlab_handle="other-boss", role="admin")

        with pytest.raises(IntegrityError), transaction.atomic():
            Operator.objects.create(gitlab_handle="third-boss", role="admin", holds_merge_pool=True)
        assert Operator.objects.admin_handles() == ("boss", "other-boss")

    def test_the_active_operators_with_no_slack_id_are_listed(self) -> None:
        Operator.objects.create(gitlab_handle="boss", role="admin", slack_id="U0BOSS")
        Operator.objects.create(gitlab_handle="Zed")
        Operator.objects.create(gitlab_handle="amy")
        Operator.objects.create(gitlab_handle="gone", active=False)

        assert Operator.objects.missing_slack_ids() == ["amy", "Zed"]


class TestOperatorAdmin(TestCase):
    def setUp(self) -> None:
        Operator.objects.all().delete()
        admin_user = get_user_model().objects.create_superuser("root", "root@example.test", "pw")
        Operator.objects.create(gitlab_handle="root", role="admin", slack_id="U0ROOT", user=admin_user)
        self.client.force_login(admin_user)

    def test_the_changelist_lists_the_registry(self) -> None:
        Operator.objects.create(gitlab_handle="boss", role="admin", slack_id="U0BOSS")

        response = self.client.get(reverse("admin:ops_operator_changelist"))

        assert response.status_code == 200
        assert "boss" in response.content.decode()

    def test_adding_a_person_without_a_slack_id_is_a_form_error(self) -> None:
        response = self.client.post(
            reverse("admin:ops_operator_add"), {"gitlab_handle": "amy", "role": "collaborator", "active": "on"}
        )

        assert response.status_code == 200
        assert "slack_id" in response.context["adminform"].form.errors
        assert not Operator.objects.filter(gitlab_handle="amy").exists()

    def test_adding_a_person_with_a_slack_id_creates_the_row(self) -> None:
        response = self.client.post(
            reverse("admin:ops_operator_add"),
            {"gitlab_handle": "amy", "slack_id": "U0AMY", "role": "collaborator", "team": "", "active": "on"},
        )

        assert response.status_code == 302
        assert Operator.objects.filter(gitlab_handle="amy", role="collaborator").exists()
