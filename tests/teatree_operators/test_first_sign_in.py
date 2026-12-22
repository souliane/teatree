"""The first admin of an instance with no chat gets a sign-in: invited without a Slack id, then a link of one use."""

from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.test import Client, TestCase

from teatree.core.models import OperatorIdentity
from teatree.core.operator_auth.dashboard_roles import DashRole, dashboard_role_of
from teatree.core.overlay_loader import get_overlay
from teatree.operators.operator_link import link_gaps
from teatree.ops.models import Operator
from teatree.seam_default.credentials import FACTORY_OVERLAY

_TERMINAL = "teatree.ops.management.commands.operators.direct_owner_action"


def _operators(*arguments: str) -> str:
    out = StringIO()
    call_command("operators", *arguments, stdout=out)
    return out.getvalue().strip()


class FirstSignInCase(TestCase):
    def setUp(self) -> None:
        Operator.objects.all().delete()
        Operator.objects.create_first_admin("Ada")
        self.patches = pytest.MonkeyPatch()
        self.patches.setattr(_TERMINAL, lambda: True)
        self.addCleanup(self.patches.undo)

    def instance(self, **overlay: str) -> None:
        config = get_overlay(FACTORY_OVERLAY).config
        for name, value in overlay.items():
            self.patches.setattr(config, name, value)


class TestAnInstanceWithoutAChat(FirstSignInCase):
    def test_the_first_admin_is_invited_without_a_slack_id_under_the_forge_the_instance_names(self) -> None:
        self.instance(code_host="github", messaging_backend="noop")

        said = _operators("invite", "ada")

        user = Operator.objects.get().user
        assert user is not None
        held = OperatorIdentity.objects.filter(user=user).values_list("platform", "handle")
        assert sorted(held) == [("github", "ada"), ("gitlab", "ada")]
        assert "created the GitHub identity" in said
        assert dashboard_role_of(user) is DashRole.ADMIN
        assert OperatorIdentity.objects.person_of_user(user.pk) == "gitlab:ada"
        assert link_gaps().rows == ()

    def test_an_instance_on_gitlab_gives_no_github_login(self) -> None:
        self.instance(code_host="gitlab", messaging_backend="noop")

        _operators("invite", "ada")

        assert list(OperatorIdentity.objects.values_list("platform", flat=True)) == ["gitlab"]


class TestAnInstanceWithAChat(FirstSignInCase):
    def test_a_row_without_a_slack_id_is_still_refused_and_reported(self) -> None:
        self.instance(messaging_backend="slack")

        with pytest.raises(CommandError, match="no Slack id"):
            _operators("invite", "ada")


class TestTheSignInLink(FirstSignInCase):
    def test_the_printed_path_signs_the_only_admin_in_once(self) -> None:
        self.instance(code_host="github", messaging_backend="noop")
        _operators("invite", "ada")

        path = _operators("sign-in-link")

        browser = Client()
        assert browser.get(path).status_code == 302
        assert browser.session["_auth_user_id"] == str(Operator.objects.get().user_id)
        assert Client().get(path).status_code == 403

    def test_an_admin_nobody_invited_is_told_the_step_before(self) -> None:
        with pytest.raises(CommandError, match="operators invite Ada"):
            _operators("sign-in-link", "ada")

    def test_an_agent_or_a_task_gets_no_link(self) -> None:
        self.patches.setattr(_TERMINAL, lambda: False)

        with pytest.raises(CommandError, match="own terminal"):
            _operators("sign-in-link")
