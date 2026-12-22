"""The operator registry is the one source of the dashboard's collaborator and admin groups."""

from django.contrib.auth import get_user_model
from django.test import TestCase

from teatree.core.operator_auth.dashboard_roles import DashRole, dashboard_role_of
from teatree.ops.models import Operator


class TestTheRegistrySuppliesTheRoleGroups(TestCase):
    def setUp(self) -> None:
        Operator.objects.all().delete()
        self.user = get_user_model().objects.create(username="bo")

    def held(self) -> tuple[list[str], bool, DashRole | None]:
        user = get_user_model().objects.get(pk=self.user.pk)
        return sorted(user.groups.values_list("name", flat=True)), user.is_staff, dashboard_role_of(user)

    def test_a_row_puts_its_user_in_the_one_group_of_its_role_and_a_change_moves_them(self) -> None:
        row = Operator.objects.create(gitlab_handle="bo", slack_id="U0BO", role="collaborator", user=self.user)
        assert self.held() == (["collaborator"], False, DashRole.COLLABORATOR)

        row.role = "admin"
        row.save()
        assert self.held() == (["admin"], True, DashRole.ADMIN)

        row.role = "collaborator"
        row.save()
        assert self.held() == (["collaborator"], False, DashRole.COLLABORATOR)

    def test_deactivating_or_deleting_the_row_takes_every_role_and_staff_access_away(self) -> None:
        row = Operator.objects.create(gitlab_handle="bo", slack_id="U0BO", role="admin", user=self.user)
        row.active = False
        row.save()
        assert self.held() == ([], False, None)

        row.active = True
        row.save()
        row.delete()
        assert self.held() == ([], False, None)

    def test_moving_a_row_to_another_user_takes_the_role_from_the_first(self) -> None:
        other = get_user_model().objects.create(username="cy")
        row = Operator.objects.create(gitlab_handle="bo", slack_id="U0BO", role="collaborator", user=self.user)

        row.user = other
        row.save()

        assert self.held() == ([], False, None)
        assert dashboard_role_of(get_user_model().objects.get(pk=other.pk)) is DashRole.COLLABORATOR
