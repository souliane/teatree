import datetime as dt
import io
import json

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.core.factory.escape_series import daily_series
from teatree.core.modelkit.escape_scope import EscapeScope
from teatree.core.models.gate_escape import GateEscape


def _escape(gate: str, reason: str, *, session: str, call: str, days_ago: int = 0) -> GateEscape:
    row = GateEscape.objects.record_agent(
        EscapeScope(
            gate=gate,
            reason=reason,
            actor="main",
            subject="/work/checkout",
            head="",
            action_digest=f"digest-{call}",
            session_id=session,
            call_id=call,
        )
    )
    GateEscape.objects.filter(pk=row.pk).update(issued_at=timezone.now() - dt.timedelta(days=days_ago))
    return row


class TestTheDailySeriesCountsEveryRecordedGateEscape(TestCase):
    def setUp(self) -> None:
        super().setUp()
        _escape("git_add_all", "the review lane cannot read the diff; filed #168", session="s1", call="1")
        _escape("git_add_all", "a scaffolded directory, first commit", session="s1", call="2")
        _escape("main_clone", "read-only investigation of the queue", session="s2", call="3")
        _escape(
            "git_add_all", "older escape, see https://gitlab.com/o/r/-/issues/9", session="s3", call="4", days_ago=1
        )

    def test_each_day_counts_every_escape_per_gate_and_per_session_with_its_disposition(self) -> None:
        yesterday, today = daily_series(days=2)

        assert [e.reason for e in today.escapes] == [
            "the review lane cannot read the diff; filed #168",
            "a scaffolded directory, first commit",
            "read-only investigation of the queue",
        ]
        assert today.per_gate() == {"git_add_all": 2, "main_clone": 1}
        assert today.per_session() == {"s1": 2, "s2": 1}
        assert [e.disposed for e in today.escapes] == [True, False, False]
        assert [e.disposed for e in yesterday.escapes] == [True]

    def test_a_quiet_day_is_in_the_series_with_no_escape(self) -> None:
        oldest = daily_series(days=3)[0]

        assert oldest.escapes == ()

    def test_the_command_prints_the_series_as_json(self) -> None:
        out = io.StringIO()

        call_command("escapes", "--days", "2", "--json", stdout=out, stderr=io.StringIO())

        rows = json.loads(out.getvalue())
        assert [(r["escapes"], r["escapes_without_disposition"]) for r in rows] == [(1, 0), (3, 2)]
        assert rows[-1]["escapes_per_gate"] == {"git_add_all": 2, "main_clone": 1}
        assert rows[-1]["escapes_per_session"] == {"s1": 2, "s2": 1}
        assert rows[-1]["reasons"]["main_clone"] == ["read-only investigation of the queue"]

    def test_the_command_prints_one_readable_line_per_day_on_stderr_and_nothing_on_stdout(self) -> None:
        out, err = io.StringIO(), io.StringIO()

        call_command("escapes", "--days", "1", stdout=out, stderr=err)

        assert "3 gate escapes (2 without a filed disposition) over 2 sessions" in err.getvalue()
        assert "git_add_all in s1 [no filed disposition]: a scaffolded directory, first commit" in err.getvalue()
        assert out.getvalue() == ""
