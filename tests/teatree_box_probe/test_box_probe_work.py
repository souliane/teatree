from unittest.mock import patch

from django.db import DatabaseError
from django.test import TestCase

from teatree.box_probe.box_probe_rows import Row, State
from teatree.box_probe.box_probe_work import red_own_mr_row, work_rows
from teatree.core.models import OwnMrDecision, OwnMrObservation, OwnMrStatus

_RED_MR = "https://gitlab.com/acme/widgets/-/merge_requests/7"


def _record_red_ticks(ticks: int, *, decision: OwnMrDecision, reason: str) -> None:
    for _ in range(ticks):
        OwnMrStatus.objects.record(
            OwnMrObservation(
                pr_url=_RED_MR,
                head_sha="a" * 40,
                ci_status="failed",
                red=True,
                decision=decision,
                reason=reason,
                facts={"pipeline_id": "4711"},
            )
        )


class TestRedOwnMrRow(TestCase):
    def test_nothing_red_is_ok(self) -> None:
        assert red_own_mr_row() == Row(
            "red-own-mr", State.OK, "0 open own merge request(s) recorded, 0 red, none stuck"
        )

    def test_a_red_head_nothing_acts_on_for_more_than_three_ticks_is_red_and_names_the_merge_request(self) -> None:
        _record_red_ticks(4, decision=OwnMrDecision.NO_ACTION, reason="no round created")

        row = red_own_mr_row()

        assert row.state is State.RED
        assert row.detail == f"{_RED_MR} red on {'a' * 12} for 4 tick(s), pipeline 4711: no round created"

    def test_a_red_head_with_its_round_in_flight_is_ok_however_long_it_runs(self) -> None:
        _record_red_ticks(5, decision=OwnMrDecision.ROUND_IN_FLIGHT, reason="round 1 in flight")

        assert red_own_mr_row() == Row(
            "red-own-mr", State.OK, "1 open own merge request(s) recorded, 1 red, none stuck"
        )

    def test_an_unreadable_record_is_a_warning_naming_the_error_type_only(self) -> None:
        with patch.object(OwnMrStatus.objects, "stuck", side_effect=DatabaseError("connection string x")):
            row = red_own_mr_row()

        assert row == Row("red-own-mr", State.WARN, "the record could not be read (DatabaseError)")

    def test_the_probe_carries_the_row_among_the_work_rows(self) -> None:
        _record_red_ticks(4, decision=OwnMrDecision.NO_ACTION, reason="no round created")

        stuck = [row for row in work_rows() if row.check == "red-own-mr"]

        assert [row.state for row in stuck] == [State.RED]
