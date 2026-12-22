from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AbstractUser
from django.contrib.sessions.models import Session
from django.test import TestCase
from django.utils import timezone

from teatree.core.models import OperatorIdentity
from teatree.operators.operator_link import link_gaps
from teatree.ops.models import Operator

_PASSWORD = "a-usable-password-for-tests"
_LOGIN_REQUIRED = "/login/"


class TestSessionEndsWithTheRegistryRow(TestCase):
    def setUp(self) -> None:
        Operator.objects.all().delete()
        self.user = self._person("amy", "Amy", identity="amy")
        self.client.force_login(self.user)

    @staticmethod
    def _person(username: str, handle: str | None, *, identity: str | None, active: bool = True) -> AbstractUser:
        user = get_user_model().objects.create_superuser(username, f"{username}@example.test", _PASSWORD)
        if identity is not None:
            OperatorIdentity.objects.create(user=user, platform="gitlab", handle=identity)
        if handle is not None:
            Operator.objects.create(
                gitlab_handle=handle, slack_id=f"U0{username.upper()}", role="admin", user=user, active=active
            )
        return user

    def test_an_admin_whose_row_points_at_them_reaches_the_admin(self) -> None:
        assert self.client.get("/admin/").status_code == 200

    def test_a_deactivated_row_sends_the_next_request_to_login_with_the_reason(self) -> None:
        Operator.objects.filter(user=self.user).update(active=False)

        response = self.client.get("/admin/", follow=True)

        assert response.redirect_chain == [(f"{_LOGIN_REQUIRED}?next=/admin/", 302)]
        assert "registry" in response.content.decode()
        assert "_auth_user_id" not in self.client.session

    def test_a_dashboard_poll_after_the_row_is_deactivated_is_told_to_redirect_and_signed_out(self) -> None:
        Operator.objects.filter(user=self.user).update(active=False)

        response = self.client.get("/dash/board/", HTTP_HX_REQUEST="true")

        assert response.status_code == 401
        assert response.headers["HX-Redirect"] == f"{_LOGIN_REQUIRED}?next=/dash/board/"
        assert "_auth_user_id" not in self.client.session

    def test_a_user_with_no_gitlab_identity_and_no_row_is_not_governed_by_the_registry(self) -> None:
        shell_only = self._person("shell", None, identity=None)
        self.client.force_login(shell_only)

        assert self.client.get("/admin/").status_code == 200

    def test_the_probe_names_each_user_whose_session_ends_and_none_a_row_vouches_for(self) -> None:
        renamed_on_gitlab = self._person("renamed", "Renamed", identity="renamed-on-gitlab")
        left = self._person("left", "Left", identity="left", active=False)
        no_row = self._person("norow", None, identity="norow")
        row_only = self._person("rowonly", "RowOnly", identity=None, active=False)
        row_deleted = self._person("deleted", "Deleted", identity="deleted")
        Operator.objects.filter(user=row_deleted).delete()
        listed = set(link_gaps().users)

        for user, session_ends in (
            (renamed_on_gitlab, False),
            (left, True),
            (no_row, True),
            (row_only, True),
            (row_deleted, True),
        ):
            with self.subTest(user=user.get_username()):
                self.client.force_login(user)

                assert self.client.get("/admin/").status_code == (302 if session_ends else 200)
                assert (user.get_username() in listed) is session_ends


class TestSessionLifetime(TestCase):
    def test_a_session_ends_twelve_hours_after_sign_in(self) -> None:
        self.client.force_login(get_user_model().objects.create_superuser("amy", "amy@example.test", _PASSWORD))

        expires = Session.objects.get(session_key=self.client.session.session_key).expire_date

        assert timedelta(hours=11, minutes=59) < expires - timezone.now() <= timedelta(hours=12)
