"""The verdict on orders in an admin's name: OK when the chain passes, RED when a set-up admin is refused."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from teatree.box_probe.box_probe_rows import State
from teatree.box_probe.on_behalf_probe import on_behalf_verdict
from teatree.cli.review.authorize import LiveAuthorization
from teatree.core.models import OnBehalfApproval, OperatorIdentity

_REFUSED = LiveAuthorization(refusal="live post is not authorized", token_required=True)


def _admin(*, gitlab: bool = True) -> None:
    user = get_user_model().objects.create_user("probe-admin", is_superuser=True, is_staff=True)
    OperatorIdentity.objects.create(user=user, platform="slack", handle="U-PROBE")
    if gitlab:
        OperatorIdentity.objects.create(user=user, platform="gitlab", handle="probe.admin")


class TestTheOnBehalfVerdict(TestCase):
    def test_a_box_with_no_admin_is_not_set_up_and_never_red(self) -> None:
        assert on_behalf_verdict()[0] is State.WARN

    def test_a_set_up_admin_passes_the_chain_and_it_leaves_nothing_behind(self) -> None:
        _admin()

        state, detail = on_behalf_verdict()

        assert state is State.OK, detail
        assert OnBehalfApproval.objects.count() == 0

    def test_an_admin_without_a_gitlab_login_is_a_warning_never_red(self) -> None:
        _admin(gitlab=False)

        assert on_behalf_verdict()[0] is State.WARN

    def test_a_set_up_admin_refused_by_the_post_check_reads_red(self) -> None:
        _admin()

        with patch("teatree.cli.review.authorize.resolve_live_authorization", return_value=_REFUSED):
            state, detail = on_behalf_verdict()

        assert state is State.RED
        assert "post check refuses" in detail
