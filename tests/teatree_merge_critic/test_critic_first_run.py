import datetime as dt
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from teatree.core.models import BotPing, CriticVerdict, Ticket
from teatree.merge_critic.critic_first_run import CriticFirstRunDigestScanner
from tests._merge_chain_fixtures import CRITIC, merge_verdict, planned_ticket

_WEEK_43 = dt.datetime(2026, 10, 21, 12, tzinfo=dt.UTC)
_WEEK_42 = dt.datetime(2026, 10, 14, 12, tzinfo=dt.UTC)
_NOW = dt.datetime(2026, 10, 28, 9, tzinfo=dt.UTC)
_KEY_43 = "critic-first-run:2026-W43"
_PASS = {"test_value": "tests/t.py::test_a", "cleanliness": "src/x.py:3"}
_FAIL_TEST_VALUE = {"test_value": "FAIL: tests/t.py::test_a REDUNDANT", "cleanliness": "src/x.py:3"}


def _first_verdict(when: dt.datetime, head: str = "a", **items: str) -> Ticket:
    ticket = planned_ticket(Ticket.State.REVIEW_REQUESTED)
    _verdict(ticket, when, head, **items)
    return ticket


def _verdict(ticket: Ticket, when: dt.datetime, head: str, **items: str) -> None:
    verdict = merge_verdict(ticket, head * 40, **items)
    CriticVerdict.objects.filter(pk=verdict.pk).update(recorded_at=when)


def _scan(now: dt.datetime = _NOW) -> None:
    CriticFirstRunDigestScanner(overlay_name="t3-teatree", clock=lambda: now).scan()


def _rows() -> list[BotPing]:
    return list(BotPing.objects.filter(idempotency_key__startswith="critic-first-run:").order_by("idempotency_key"))


def _digest() -> str:
    out = StringIO()
    call_command("notify", "digest", "--since-hours", "168", stdout=out)
    return out.getvalue()


class TestTheWeeklyFirstRunPassRate(TestCase):
    def test_it_records_one_pulled_line_for_the_last_complete_week_that_the_digest_reads_back(self) -> None:
        _first_verdict(_WEEK_43, **_PASS)
        _first_verdict(_WEEK_43, **_FAIL_TEST_VALUE)

        _scan()

        [row] = _rows()
        assert row.idempotency_key == _KEY_43
        assert row.status == BotPing.Status.PULLED
        assert row.text.splitlines()[0] == (
            "Merge critic, 2026-W43: 1 of 2 tickets passed on the first run (50%), target 90%."
        )
        assert "test_value 1, cleanliness 0" in row.text
        assert "Merge critic, 2026-W43: 1 of 2" in _digest()

    def test_a_first_fail_followed_by_a_pass_counts_as_failed(self) -> None:
        ticket = _first_verdict(_WEEK_43, **_FAIL_TEST_VALUE)
        _verdict(ticket, _WEEK_43 + dt.timedelta(hours=2), "b", **_PASS)

        _scan()

        assert _rows()[0].text.startswith("Merge critic, 2026-W43: 0 of 1")

    def test_an_uncited_first_pass_counts_as_failed(self) -> None:
        ticket = planned_ticket(Ticket.State.REVIEW_REQUESTED)
        items = [
            {"slug": "test_value", "status": "pass", "citation": ""},
            {"slug": "cleanliness", "status": "pass", "citation": "src/x.py:3"},
        ]
        verdict = CriticVerdict.record_from_envelope(
            ticket=ticket, transition="merge", head_sha="a" * 40, envelope={"grader_identity": CRITIC, "items": items}
        )
        CriticVerdict.objects.filter(pk=verdict.pk).update(recorded_at=_WEEK_43)

        _scan()

        assert _rows()[0].text.startswith("Merge critic, 2026-W43: 0 of 1")

    def test_a_ticket_is_counted_once_in_the_week_of_its_first_verdict_only(self) -> None:
        ticket = _first_verdict(_WEEK_42, **_FAIL_TEST_VALUE)
        _verdict(ticket, _WEEK_43, "b", **_PASS)

        _scan()

        assert _rows()[0].text.startswith("Merge critic, 2026-W43: no ticket reached a first merge verdict")

    def test_a_rescan_in_the_same_week_records_nothing_and_the_next_week_records_its_own(self) -> None:
        _first_verdict(_WEEK_43, **_PASS)

        _scan()
        _scan(_NOW + dt.timedelta(days=2))

        assert [row.idempotency_key for row in _rows()] == [_KEY_43]

        _scan(_NOW + dt.timedelta(days=7))

        assert [row.idempotency_key for row in _rows()] == [_KEY_43, "critic-first-run:2026-W44"]

    def test_the_running_total_counts_every_ticket_whose_first_verdict_is_on_record(self) -> None:
        _first_verdict(_WEEK_42, **_PASS)
        _first_verdict(_WEEK_43, **_FAIL_TEST_VALUE)

        _scan()

        assert "Since the first recorded verdict: 1 of 2 (50%)." in _rows()[0].text
