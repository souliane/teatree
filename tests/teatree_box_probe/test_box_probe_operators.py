from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import OperationalError
from django.test import TestCase

from teatree.box_probe.box_probe_operators import OPERATORS_CHECK, operators_row
from teatree.box_probe.box_probe_rows import State
from teatree.core.models import OperatorIdentity
from teatree.core.models.operator_identity import GoogleSignIn
from teatree.ops.models import Operator

_PASSWORD = "a-usable-password-for-tests"


class TestOperatorsRow(TestCase):
    def setUp(self) -> None:
        Operator.objects.all().delete()
        get_user_model().objects.all().delete()

    def test_people_who_were_all_invited_are_ok(self) -> None:
        Operator.objects.create(gitlab_handle="Amy", slack_id="U0AMY")
        call_command("operators", "invite", "amy")

        row = operators_row()

        assert (row.check, row.state) == (OPERATORS_CHECK, State.OK)

    def test_a_registry_row_nobody_invited_is_listed_with_what_it_lacks(self) -> None:
        Operator.objects.create(gitlab_handle="Amy", slack_id="U0AMY")
        zed = get_user_model().objects.create_user("zed", "zed@example.test", _PASSWORD)
        OperatorIdentity.objects.create(user=zed, platform="gitlab", handle="zed")
        Operator.objects.create(gitlab_handle="Zed", slack_id="U0ZED", user=zed)
        yan = get_user_model().objects.create_user("yan", "yan@example.test", _PASSWORD)
        Operator.objects.create(gitlab_handle="Yan", slack_id="U0YAN", user=yan)

        row = operators_row()

        assert row.state is State.WARN
        assert "Amy (no user)" in row.detail
        assert "Yan (no GitLab identity)" in row.detail
        assert "Zed (no Slack identity)" in row.detail

    def test_a_second_slack_identity_beside_the_registry_id_is_listed(self) -> None:
        Operator.objects.create(gitlab_handle="Amy", slack_id="U0AMY")
        call_command("operators", "invite", "amy")
        amy = get_user_model().objects.get(username="amy")
        OperatorIdentity.objects.create(user=amy, platform="slack", handle="U0OLD")

        row = operators_row()

        assert row.state is State.WARN
        assert "Amy (a Slack identity besides the registry id)" in row.detail

    def test_an_inactive_registry_row_is_not_listed(self) -> None:
        Operator.objects.create(gitlab_handle="Gone", slack_id="U0GONE", active=False)

        assert operators_row().state is State.OK

    def test_an_active_user_without_an_active_registry_row_is_listed(self) -> None:
        Operator.objects.create(gitlab_handle="Gone", slack_id="U0GONE", active=False)
        leaver = get_user_model().objects.create_user("gone", "gone@example.test", _PASSWORD)
        OperatorIdentity.objects.create(user=leaver, platform="gitlab", handle="gone")
        get_user_model().objects.create_user("shell", "shell@example.test", _PASSWORD)
        get_user_model().objects.create_user("retired", "retired@example.test", _PASSWORD, is_active=False)

        row = operators_row()

        assert row.state is State.WARN
        assert "gone" in row.detail
        assert "shell" in row.detail
        assert "retired" not in row.detail

    def test_a_registry_the_database_cannot_answer_is_a_warning_not_a_crashed_probe(self) -> None:
        with patch("teatree.operators.operator_link.Operator.objects") as registry:
            registry.filter.side_effect = OperationalError("no such column: ops_operator.user_id")

            row = operators_row()

        assert (row.check, row.state) == (OPERATORS_CHECK, State.WARN)
        assert "could not be read" in row.detail
        assert "no such column" not in row.detail

    def test_a_person_who_signed_themselves_up_over_https_is_not_a_gap(self) -> None:
        OperatorIdentity.objects.signed_in(
            GoogleSignIn("new@example.com", hosted_domain="example.com"), signup_domain="example.com"
        )

        assert operators_row().state is State.OK

    def test_a_staff_user_holding_only_a_google_identity_is_still_a_gap(self) -> None:
        staff = get_user_model().objects.create_user("root", "root@example.test", _PASSWORD, is_staff=True)
        OperatorIdentity.objects.create(user=staff, platform="google", handle="root@example.com")

        row = operators_row()

        assert row.state is State.WARN
        assert "root" in row.detail
