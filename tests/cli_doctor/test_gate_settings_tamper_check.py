# test-path: cross-cutting — the doctor check reads the owner channel through the core gate and the health registry.
import pytest
from django.test import TestCase

from teatree.cli.doctor.checks_gate_inertness import _check_gates_shipped_inert
from teatree.core.factory.operational_health import HealthStatus, read_health
from teatree.core.models.config_setting import ConfigSetting
from tests._loop_principal_env import pinned_loop_principal

GATE = "foreign_branch_push_gate_enabled"
AGENT = "5f1c2a9e-1111-4222-8333-944455556666"


class TestTheDoctorReportsAGateSettingTheOwnerChannelDoesNotExplain(TestCase):
    @pytest.fixture(autouse=True)
    def _capture(self, capsys: pytest.CaptureFixture[str]) -> None:
        self.capsys = capsys

    def test_the_owners_first_doctor_run_attests_the_live_state_and_says_so(self) -> None:
        with pinned_loop_principal(AGENT):
            ConfigSetting.objects.set_value(GATE, value=False)

        with pinned_loop_principal(""):
            _check_gates_shipped_inert()

        assert f"attested {GATE}" in self.capsys.readouterr().out

    def test_a_drift_after_the_baseline_fails_the_check_and_reddens_health(self) -> None:
        with pinned_loop_principal(""):
            ConfigSetting.objects.set_value(GATE, value=True)
        with pinned_loop_principal(AGENT):
            ConfigSetting.objects.set_value(GATE, value=False)

        with pinned_loop_principal(""):
            _check_gates_shipped_inert()

        out = self.capsys.readouterr().out
        assert f"FAIL  Gate setting changed outside the owner channel: {GATE}" in out
        assert read_health().status == HealthStatus.RED

    def test_an_agent_running_doctor_attests_nothing(self) -> None:
        with pinned_loop_principal(AGENT):
            ConfigSetting.objects.set_value(GATE, value=False)
            _check_gates_shipped_inert()

        assert "attested" not in self.capsys.readouterr().out

    def test_a_clean_state_prints_nothing_about_it(self) -> None:
        with pinned_loop_principal(""):
            ConfigSetting.objects.set_value(GATE, value=False)
            _check_gates_shipped_inert()

        assert "outside the owner channel" not in self.capsys.readouterr().out

    def test_the_check_says_how_it_tells_the_owner_from_an_agent(self) -> None:
        with pinned_loop_principal(""):
            ConfigSetting.objects.set_value(GATE, value=False)
            _check_gates_shipped_inert()

        out = self.capsys.readouterr().out
        assert "names the writer from the session environment" in out
        assert "removes or overrides it is recorded as the owner's" in out

    def test_the_baselined_rows_are_named_by_key_and_never_by_value(self) -> None:
        with pinned_loop_principal(AGENT):
            ConfigSetting.objects.set_value(GATE, value=["someone-private"])

        with pinned_loop_principal(""):
            _check_gates_shipped_inert()

        out = self.capsys.readouterr().out
        assert GATE in out
        assert "someone-private" not in out
