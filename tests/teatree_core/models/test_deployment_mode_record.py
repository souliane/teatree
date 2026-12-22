"""The instance's recorded deployment mode: written once at first init, changed only by the admin verb."""

from io import StringIO

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.models import DeploymentModeRecord
from teatree.deploy_roles import EX_USAGE
from teatree.deployment_mode import MODE_SETTING, DeploymentMode

COMPANY, PERSONAL = DeploymentMode.COMPANY, DeploymentMode.PERSONAL


class TestTheRecord(TestCase):
    def test_the_first_record_stays_and_a_change_replaces_it(self) -> None:
        records = DeploymentModeRecord.objects

        assert records.recorded() is None
        assert (records.record_first(PERSONAL), records.record_first(COMPANY)) == (PERSONAL, PERSONAL)
        assert (records.change_to(COMPANY), records.recorded()) == (PERSONAL, COMPANY)
        assert records.count() == 1


class TestTheCommand(TestCase):
    def _run(self, *arguments: str, setting: str = "") -> str:
        out = StringIO()
        with pytest.MonkeyPatch.context() as env:
            env.setenv(MODE_SETTING, setting)
            call_command("deployment_mode", *arguments, stdout=out, stderr=StringIO())
        return out.getvalue()

    def test_init_records_the_setting_once_and_refuses_a_later_setting_that_disagrees(self) -> None:
        assert "recorded personal" in self._run("record", setting="personal")
        assert "recorded personal" in self._run("record", setting="personal")

        for setting in ("", "company"):
            with self.subTest(setting=setting), pytest.raises(SystemExit) as refused:
                self._run("record", setting=setting)
            assert refused.value.code == EX_USAGE
        assert DeploymentModeRecord.objects.recorded() is PERSONAL

    def test_an_unset_setting_records_company_as_before(self) -> None:
        assert "recorded company" in self._run("record")

    def test_the_admin_verb_changes_the_record_and_says_what_to_set_next(self) -> None:
        self._run("record", setting="personal")

        said = self._run("change", "company", setting="personal")

        assert "from personal to company" in said
        assert f"{MODE_SETTING}=company" in said
        assert DeploymentModeRecord.objects.recorded() is COMPANY
