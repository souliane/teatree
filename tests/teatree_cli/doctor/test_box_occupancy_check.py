"""``_check_box_occupancy`` — the factory's own count beside the measured admission count.

The state nothing reported: a parallel fan-out took the box from load 14 to 53 and 16 GB
to 1 GB free while the factory correctly held intake at 3. Every factory surface counts
only what the factory started, so all of them read green at once. The check prints the
factory's agents in flight beside the measured admission line (count, bound, occupied,
sources, holding reason) on every run, so the difference is a fact the operator reads.

Advisory by design: a held box is a fact about the machine, not a fault in the factory,
so the verdict is always True and the run never reddens on it.
"""

from unittest.mock import patch

import django.test

import teatree.cli.doctor.run_checks as doctor_runner
from teatree.cli.doctor.checks_admission_pressure import _check_box_occupancy
from teatree.core.admission.measured_admission import Decision
from teatree.core.models import Task

_CAPACITY = "teatree.core.agent_admission.read_capacity"


_HEALTHY = Decision(4, "pinned healthy host", 4, hold=False, inputs={})
_PERIL = Decision(0, "peril: measured memory", 4, hold=True, inputs={})


def _report(*, agents: int = 3, decision: Decision = _HEALTHY) -> str:
    """The check's own output for a stated fleet, with its verdict asserted advisory."""
    with (
        patch.object(Task.objects, "claimed_agent_count", return_value=agents),
        patch(_CAPACITY, return_value=decision),
        patch("typer.echo") as echo,
    ):
        assert _check_box_occupancy() is True
    return "\n".join(str(call.args[0]) for call in echo.call_args_list)


class TestAlwaysPrintsBothNumbers(django.test.TestCase):
    """Both numbers, on every run.

    The actionable thing is the DIFFERENCE between the factory's agents and the measured
    count, which a check that speaks only when it is unhappy can never show.
    """

    def test_a_quiet_box_still_reports_the_pair(self) -> None:
        report = _report()

        assert report.startswith("OK    Box occupancy")
        assert "factory agents in flight: 3" in report
        assert "measured count 4" in report

    def test_a_held_box_warns_and_names_the_reason(self) -> None:
        report = _report(decision=_PERIL)

        assert report.startswith("WARN  Box occupancy")
        assert "factory agents in flight: 3" in report
        assert "peril: measured memory" in report

    def test_an_idle_factory_on_a_held_box_is_still_reported(self) -> None:
        # The recorded shape: nothing the factory owns is running, and the box is melting.
        report = _report(agents=0, decision=_PERIL)

        assert report.startswith("WARN")
        assert "factory agents in flight: 0" in report


class TestWiredIntoTheRun(django.test.TestCase):
    def test_the_doctor_run_actually_calls_it(self) -> None:
        # An advisory check returns True either way, so no aggregate verdict can prove it
        # runs — and a check no orchestration list evaluates prints for nobody.
        with patch.object(doctor_runner, "_check_box_occupancy", return_value=True) as called:
            doctor_runner._run_loop_intent_gates()
        assert called.called


class TestNeverRedensTheRun(django.test.TestCase):
    def test_a_hold_is_a_warn_not_a_fail(self) -> None:
        # A red run the operator can do nothing about from inside the factory trains
        # them to ignore red runs — `_report` asserts the True verdict.
        assert _report(agents=0, decision=_PERIL)

    def test_a_check_that_cannot_read_is_a_failure(self) -> None:
        with patch(_CAPACITY, side_effect=RuntimeError("no /proc")), patch("typer.echo") as echo:
            assert _check_box_occupancy() is False
        assert "Box-occupancy could not be checked" in str(echo.call_args_list[0].args[0])
