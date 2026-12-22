"""``_check_red_own_merge_requests`` — a red own merge request nothing is fixing is a fault, not a quiet skip."""

import contextlib
import datetime as dt
import io
from unittest.mock import patch

import django.test
from django.db import DatabaseError
from django.utils import timezone

import teatree.cli.doctor.run_checks as doctor_runner
from teatree.cli.doctor.checks_loop import _check_red_own_merge_requests
from teatree.cli.doctor.run_checks import _run_loop_intent_gates
from teatree.core.models import OwnMrDecision, OwnMrObservation, OwnMrStatus

_URL = "https://gitlab.com/acme/widgets/-/merge_requests/7"
_HEAD = "a" * 40


def _seed(ticks: int, *, decision: OwnMrDecision, reason: str, now: dt.datetime | None = None) -> None:
    for _ in range(ticks):
        OwnMrStatus.objects.record(
            OwnMrObservation(
                pr_url=_URL,
                head_sha=_HEAD,
                ci_status="failed",
                red=True,
                decision=decision,
                reason=reason,
                facts={"pipeline_id": "4711"},
            ),
            now=now,
        )


def _run() -> tuple[bool, list[str]]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        ok = _check_red_own_merge_requests()
    return ok, [line for line in out.getvalue().splitlines() if line]


class TestRedOwnMergeRequestsCheck(django.test.TestCase):
    def test_an_empty_record_says_nothing(self) -> None:
        assert _run() == (True, [])

    def test_a_seeded_red_head_with_no_round_and_no_card_is_a_fault_naming_the_merge_request(self) -> None:
        _seed(4, decision=OwnMrDecision.NO_ACTION, reason="no round created")

        assert _run() == (
            False,
            [
                f"FAIL  {_URL} red on {_HEAD[:12]} for 4 tick(s), pipeline 4711: no round created"
                + " — no fix round in flight and no owner card"
            ],
        )

    def test_a_red_head_at_three_ticks_is_listed_but_not_yet_a_fault(self) -> None:
        _seed(3, decision=OwnMrDecision.NO_ACTION, reason="no round created")

        ok, lines = _run()

        assert ok is True
        assert lines == [f"INFO  {_URL} red on {_HEAD[:12]} for 3 tick(s), pipeline 4711: no round created"]

    def test_a_red_head_with_its_round_in_flight_is_listed_not_faulted_however_long_it_runs(self) -> None:
        _seed(6, decision=OwnMrDecision.ROUND_IN_FLIGHT, reason="round 1 in flight")

        ok, lines = _run()

        assert ok is True
        assert lines[0].startswith("INFO  ")

    def test_a_green_head_is_listed_with_its_pipeline_status_and_reason(self) -> None:
        OwnMrStatus.objects.record(
            OwnMrObservation(
                pr_url=_URL,
                head_sha=_HEAD,
                ci_status="pending",
                red=False,
                decision=OwnMrDecision.NO_ACTION,
                reason="pending",
            )
        )

        assert _run() == (True, [f"INFO  {_URL} pending on {_HEAD[:12]}, pipeline not read: pending"])

    def test_a_recorded_merge_status_is_listed_beside_the_pipeline(self) -> None:
        OwnMrStatus.objects.record(
            OwnMrObservation(
                pr_url=_URL,
                head_sha=_HEAD,
                ci_status="success",
                red=False,
                decision=OwnMrDecision.NO_ACTION,
                reason="success",
                facts={"pipeline_id": "4711", "merge_state": {"merge_status": "need_rebase"}},
            )
        )

        assert _run() == (True, [f"INFO  {_URL} success on {_HEAD[:12]}, pipeline 4711, merge need_rebase: success"])

    def test_a_record_the_scanner_stopped_refreshing_is_not_reported(self) -> None:
        _seed(
            4, decision=OwnMrDecision.NO_ACTION, reason="no round created", now=timezone.now() - dt.timedelta(hours=2)
        )

        assert _run() == (True, [])

    def test_an_unreadable_record_warns_and_does_not_fail_the_run(self) -> None:
        with patch.object(OwnMrStatus.objects, "current", side_effect=DatabaseError("no such table")):
            assert _run() == (True, ["WARN  Red-own-merge-request check crashed: DatabaseError: no such table"])


class TestDoctorWiring(django.test.TestCase):
    def test_a_seeded_unattended_red_head_fails_the_doctor_run_verdict(self) -> None:
        with (
            patch.object(doctor_runner, "_check_intent_freshness", return_value=True),
            patch.object(doctor_runner, "_check_intake_budget_deadlock", return_value=True),
            patch.object(doctor_runner, "_check_loop_schedule_liveness", return_value=True),
            patch.object(doctor_runner, "_check_shipped_seed_inertness", return_value=True),
            patch.object(doctor_runner, "_check_t3_master_unheld_while_loops_tick", return_value=True),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            assert _run_loop_intent_gates() is True
            _seed(4, decision=OwnMrDecision.NO_ACTION, reason="no round created")
            assert _run_loop_intent_gates() is False
