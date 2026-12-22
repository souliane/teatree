"""The visual QA seed must make every declared route renderable."""

from django.contrib.auth import get_user_model
from django.test import TestCase

from e2e.dash.seed import LONG_BRANCH, LONG_TITLE, LOOP_NAME, UNBROKEN, seed_board


class TestSeed(TestCase):
    def test_seed_creates_a_passwordless_operator_for_the_scratch_login(self) -> None:
        seed_board()

        user = get_user_model().objects.get(is_superuser=True)
        assert not user.has_usable_password()


def test_the_layout_labels_are_the_worst_lengths_the_dashboard_has_seen() -> None:
    assert len(LONG_TITLE) == 200
    assert len(LONG_BRANCH) == 120
    assert len(UNBROKEN) == 80
    assert " " not in UNBROKEN
    assert len(LOOP_NAME) == 64
    assert " " not in LOOP_NAME
