"""`bootstrap_admin` registers the first admin of a fresh instance once, and only while no admin exists."""

from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.test import TestCase

from teatree.operators.first_admin import HANDLE_VARIABLE, SLACK_ID_VARIABLE
from teatree.ops.models import Operator

COMMAND = "teatree.ops.management.commands.bootstrap_admin"


def _bootstrap(*arguments: str) -> str:
    out = StringIO()
    call_command("bootstrap_admin", *arguments, stdout=out)
    return out.getvalue()


class TestTheFirstAdminOfAFreshInstance(TestCase):
    def setUp(self) -> None:
        Operator.objects.all().delete()
        terminal = pytest.MonkeyPatch()
        terminal.setattr(f"{COMMAND}.direct_owner_action", lambda: True)
        self.addCleanup(terminal.undo)

    def test_an_empty_registry_gets_one_active_admin_row_and_the_next_step(self) -> None:
        said = _bootstrap("Ada", "--slack-id", "U0ADA")

        row = Operator.objects.get()
        assert (row.gitlab_handle, row.slack_id, row.role, row.active) == ("Ada", "U0ADA", "admin", True)
        assert "operators invite Ada" in said

    def test_the_handle_and_slack_id_come_from_the_environment_when_not_given(
        self,
    ) -> None:
        with pytest.MonkeyPatch.context() as env:
            env.setenv(HANDLE_VARIABLE, " ada ")
            env.setenv(SLACK_ID_VARIABLE, "U0ADA")
            _bootstrap()

        assert list(Operator.objects.values_list("gitlab_handle", "slack_id", "role")) == [("ada", "U0ADA", "admin")]

    def test_running_it_again_for_the_same_admin_changes_nothing_and_succeeds(self) -> None:
        _bootstrap("ada")

        said = _bootstrap("ADA")

        assert Operator.objects.count() == 1
        assert "already an admin" in said

    def test_the_first_admin_holds_the_merge_pool(self) -> None:
        _bootstrap("ada")

        assert Operator.objects.merge_account_handle() == "ada"

    def test_an_only_admin_without_the_merge_pool_gets_it_on_the_next_run(self) -> None:
        Operator.objects.create(gitlab_handle="ada", slack_id="U0ADA", role="admin")

        said = _bootstrap("ada")

        assert Operator.objects.merge_account_handle() == "ada"
        assert "now holds the merge pool" in said

    def test_an_admin_beside_another_active_admin_is_not_given_the_merge_pool(self) -> None:
        Operator.objects.create(gitlab_handle="ada", slack_id="U0ADA", role="admin")
        Operator.objects.create(gitlab_handle="bob", slack_id="U0BOB", role="admin")

        said = _bootstrap("ada")

        assert Operator.objects.merge_account_handle() == ""
        assert "nothing changed" in said

    def test_an_active_admin_beside_a_deactivated_admin_is_the_only_admin_and_gets_the_merge_pool(self) -> None:
        Operator.objects.create(gitlab_handle="ada", slack_id="U0ADA", role="admin")
        Operator.objects.create(gitlab_handle="bob", slack_id="U0BOB", role="admin", active=False)

        said = _bootstrap("ada")

        assert Operator.objects.merge_account_handle() == "ada"
        assert "now holds the merge pool" in said

    def test_the_merge_pool_held_by_a_deactivated_admin_moves_to_the_only_active_admin(self) -> None:
        Operator.objects.create(gitlab_handle="ada", slack_id="U0ADA", role="admin")
        Operator.objects.create(
            gitlab_handle="bob", slack_id="U0BOB", role="admin", active=False, holds_merge_pool=True
        )

        said = _bootstrap("ada")

        assert list(Operator.objects.filter(holds_merge_pool=True).values_list("gitlab_handle", flat=True)) == ["ada"]
        assert "taken from bob" in said

    def test_the_merge_pool_held_by_an_active_admin_stays_where_it_is_beside_another_active_admin(self) -> None:
        Operator.objects.create(gitlab_handle="ada", slack_id="U0ADA", role="admin")
        Operator.objects.create(gitlab_handle="bob", slack_id="U0BOB", role="admin", holds_merge_pool=True)

        said = _bootstrap("ada")

        assert Operator.objects.merge_account_handle() == "bob"
        assert "nothing changed" in said

    def test_the_first_admin_takes_the_merge_pool_from_a_row_that_is_no_admin(self) -> None:
        Operator.objects.create(gitlab_handle="carl", slack_id="U0CARL", active=False, holds_merge_pool=True)

        _bootstrap("ada")

        assert Operator.objects.merge_account_handle() == "ada"
        assert not Operator.objects.get(gitlab_handle="carl").holds_merge_pool

    def test_another_admin_refuses_it_and_adds_no_row(self) -> None:
        _bootstrap("ada")

        with pytest.raises(CommandError, match="already has an admin"):
            _bootstrap("bob")

        assert list(Operator.objects.values_list("gitlab_handle", flat=True)) == ["ada"]

    def test_an_inactive_admin_still_counts_as_an_admin(self) -> None:
        Operator.objects.create(gitlab_handle="ada", slack_id="U0ADA", role="admin", active=False)

        for handle in ("ada", "bob"):
            with self.subTest(handle=handle), pytest.raises(CommandError, match="already has an admin"):
                _bootstrap(handle)

        assert Operator.objects.get().active is False

    def test_a_handle_with_a_collaborator_row_is_refused_and_keeps_its_role(self) -> None:
        Operator.objects.create(gitlab_handle="ada", slack_id="U0ADA", role="collaborator")

        with pytest.raises(CommandError, match="collaborator role"):
            _bootstrap("Ada")

        assert Operator.objects.get().role == "collaborator"

    def test_no_handle_anywhere_is_refused_by_name_of_the_variable(self) -> None:
        with pytest.MonkeyPatch.context() as env:
            env.delenv(HANDLE_VARIABLE, raising=False)
            with pytest.raises(CommandError, match=HANDLE_VARIABLE):
                _bootstrap()

        assert not Operator.objects.exists()


class TestTheCommandRunsOnlyFromAPersonsTerminal(TestCase):
    def test_an_agent_or_task_is_refused_and_adds_no_row(self) -> None:
        Operator.objects.all().delete()

        with pytest.MonkeyPatch.context() as terminal:
            terminal.setattr(f"{COMMAND}.direct_owner_action", lambda: False)
            with pytest.raises(CommandError, match="own terminal"):
                _bootstrap("ada")

        assert not Operator.objects.exists()
