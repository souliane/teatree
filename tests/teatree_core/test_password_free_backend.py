from django.contrib.auth import authenticate, get_user_model
from django.test import TestCase

from teatree.core.operator_auth.operator_login import create_local_login_link

_PASSWORD = "a-usable-password-for-tests"


class TestNoPasswordAuthenticates(TestCase):
    def setUp(self) -> None:
        self.admin = get_user_model().objects.create_superuser("admin", "admin@example.test", _PASSWORD)

    def test_the_right_password_of_a_user_with_a_usable_password_authenticates_nobody(self) -> None:
        assert self.admin.has_usable_password()

        assert authenticate(username="admin", password=_PASSWORD) is None

    def test_a_local_login_link_still_keeps_the_operator_signed_in(self) -> None:
        link = create_local_login_link(self.admin, "/admin/")

        assert self.client.get(link).status_code == 302
        assert self.client.get("/admin/").status_code == 200
