"""A wait outside the factory that the owner records on a ticket is the owner's time on its card, not the factory's."""

import datetime as dt
import os
import re
from io import StringIO
from itertools import count
from unittest import mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase, TransactionTestCase

from teatree.core.models import PullRequest, Ticket
from teatree.forge_client.gitlab_merge_request import MergeRequestUnreadableError
from teatree.ops.management.commands.scorecard import Command
from teatree.ops.models import Operator
from teatree.ops.models.owner_ask_message import Disposition, OwnerAskMessage
from teatree.scorecard.classes import CauseClass
from teatree.scorecard.constants import MR_KEY, TICKET_KEY, WAITS_KEY
from teatree.scorecard.ticket_card import build_ticket_card
from tests._fake_gitlab_merge_request import FakeMergeRequest
from tests._owner_ask_kit import OWNER_SLACK_ID, core_agrees_on_the_owner, owner_dm, register_owner
from tests._scorecard_kit import move, task, ticket

_START = "2026-11-04T15:25:00+00:00"
_END = "2026-11-05T06:14:00+00:00"
_REASON = "the owner paused the factory"
_OPENED = dt.datetime(2026, 11, 4, 6, 14, 35, tzinfo=dt.UTC)
_MERGED = dt.datetime(2026, 11, 6, 21, 2, tzinfo=dt.UTC)
_TS = count(1)
_REMOTE_CLI_ENV = {"T3_OVERLAY_NAME": "t3-teatree", "T3_LOOP_SESSION_ID": "attended-5b0c"}


def _call(row: Ticket, start: str, end: str, reason: str, message: str) -> str:
    out = StringIO()
    with core_agrees_on_the_owner():
        call_command(
            "scorecard",
            "annotate",
            *("--ticket", str(row.pk), "--external-wait", start, end, "--reason", reason, "--message", message),
            stdout=out,
        )
    return out.getvalue()


def _owner_says(text: str, *, user: str = OWNER_SLACK_ID) -> str:
    ts = f"1794200000.{next(_TS):06d}"
    owner_dm(ts, user=user, text=text)
    return ts


def _annotate(row: Ticket, start: str = _START, end: str = _END, reason: str = _REASON) -> str:
    """The owner types the wait to the factory in Slack, and the command is run on that message."""
    return _call(row, start, end, reason, _owner_says(f"wait ticket {row.pk} {start} {end} {reason}"))


def _opened_ticket(number: int) -> Ticket:
    row = ticket(number)
    move(row, "not_started", "work_started", _OPENED)
    return row


def _merged_ticket(number: int) -> Ticket:
    row = _opened_ticket(number)
    move(row, "pr_opened", "merged", _MERGED)
    return row


def _first_started_ticket() -> Ticket:
    row = _opened_ticket(654)
    task(row, "planning", created=_OPENED, admitted=_OPENED)
    return row


class _OwnerRegistered(TestCase):
    def setUp(self) -> None:
        register_owner()


@pytest.mark.django_db
class TestAnnotatingAWait(_OwnerRegistered):
    def test_the_wait_is_stored_on_the_ticket_with_its_reason_and_the_owner_message_that_asked_for_it(self) -> None:
        row = _opened_ticket(900)
        ts = _owner_says(f"Wait ticket {row.pk} {_START} {_END} {_REASON}.")

        message = _call(row, _START, _END, _REASON, ts)

        row.refresh_from_db()
        assert row.extra[WAITS_KEY] == [
            {"start": _START, "end": _END, "reason": _REASON, "by": OWNER_SLACK_ID, "message": ts}
        ]
        assert "14.8 h" in message

    def test_a_time_without_an_offset_is_read_as_utc(self) -> None:
        row = _opened_ticket(901)

        _annotate(row, "2026-11-04T15:25:00", "2026-11-05T06:14:00")

        row.refresh_from_db()
        assert row.extra[WAITS_KEY][0]["start"] == _START

    def test_a_wait_that_ends_before_it_starts_a_blank_reason_and_a_finished_card_are_refused(self) -> None:
        row = _opened_ticket(902)
        with pytest.raises(CommandError, match="must end after it starts"):
            _annotate(row, _END, _START)
        with pytest.raises(CommandError, match="a reason is required"):
            _annotate(row, reason="  ")
        row.merge_extra(set_keys={TICKET_KEY: {"line": "done"}})
        with pytest.raises(CommandError, match="already has its scorecard"):
            _annotate(row)

        row.refresh_from_db()
        assert WAITS_KEY not in row.extra


@pytest.mark.django_db
class TestOnlyTheOwnerAnnotates(_OwnerRegistered):
    def test_the_owner_message_records_the_wait_through_the_remote_cli_with_no_terminal(self) -> None:
        row = _opened_ticket(903)
        ts = _owner_says(f"wait ticket {row.pk} {_START} {_END} {_REASON}")

        with mock.patch.dict(os.environ, _REMOTE_CLI_ENV), mock.patch("sys.stdin", StringIO()):
            _call(row, _START, _END, _REASON, ts)

        row.refresh_from_db()
        assert [entry["message"] for entry in row.extra[WAITS_KEY]] == [ts]
        assert OwnerAskMessage.objects.get(durable_key=f"slack:t3-teatree:{ts}").disposition == Disposition.NOT_AN_ASK

    def test_an_agent_without_an_owner_message_is_refused_and_stores_nothing(self) -> None:
        row = _opened_ticket(904)

        with (
            mock.patch.dict(os.environ, {**_REMOTE_CLI_ENV, "CLAUDECODE": "1"}),
            pytest.raises(
                CommandError,
                match="a wait is annotated from the owner's reply on Slack or a recorded owner grant: no direct message",
            ),
        ):
            _call(row, _START, _END, "an agent shortens its own lost time", "1794200000.999999")

        row.refresh_from_db()
        assert WAITS_KEY not in row.extra

    def test_the_owner_names_the_ticket_by_its_forge_number(self) -> None:
        row = _opened_ticket(912)
        Ticket.objects.filter(pk=row.pk).update(
            issue_url="https://gitlab.com/example-group/example-product/-/issues/53"
        )
        row.refresh_from_db()
        assert row.ticket_number == "53" != str(row.pk)

        _call(row, _START, _END, _REASON, _owner_says(f"wait ticket #53 {_START} {_END} {_REASON}"))

        row.refresh_from_db()
        assert [entry["start"] for entry in row.extra[WAITS_KEY]] == [_START]

    def test_a_message_from_someone_else_or_one_that_states_another_wait_is_refused(self) -> None:
        row = _opened_ticket(905)
        Operator.objects.create(gitlab_handle="colleague", slack_id="U0COLLEAGUE", role="collaborator", active=True)
        colleague = _owner_says(f"wait ticket {row.pk} {_START} {_END} {_REASON}", user="U0COLLEAGUE")
        other_wait = _owner_says(f"wait ticket {row.pk} {_START} 2026-11-06T06:14:00+00:00 {_REASON}")
        other_ticket = _owner_says(f"wait ticket 1{row.pk} {_START} {_END} {_REASON}")

        with pytest.raises(CommandError, match="is not from the owner"):
            _call(row, _START, _END, _REASON, colleague)
        for ts in (other_wait, other_ticket):
            with pytest.raises(CommandError, match="does not state this wait"):
                _call(row, _START, _END, _REASON, ts)

        row.refresh_from_db()
        assert WAITS_KEY not in row.extra


@pytest.mark.django_db
class TestAWaitMustFitTheTicket(_OwnerRegistered):
    def test_a_wait_before_the_ticket_started_or_after_now_is_refused(self) -> None:
        row = _opened_ticket(906)
        with pytest.raises(CommandError, match="inside the ticket's lifetime"):
            _annotate(row, "2026-11-03T10:00:00+00:00", _END)
        with pytest.raises(CommandError, match="inside the ticket's lifetime"):
            _annotate(row, _START, "2999-01-01T00:00:00+00:00")

        row.refresh_from_db()
        assert WAITS_KEY not in row.extra

    def test_a_merged_ticket_awaiting_its_card_takes_a_wait_up_to_its_merge_and_no_later(self) -> None:
        row = _merged_ticket(907)
        with pytest.raises(CommandError, match=re.escape(f"to {_MERGED.isoformat()}")):
            _annotate(row, "2026-11-06T20:00:00+00:00", "2026-11-06T22:00:00+00:00")

        _annotate(row, "2026-11-06T20:00:00+00:00", _MERGED.isoformat())

        row.refresh_from_db()
        assert [entry["end"] for entry in row.extra[WAITS_KEY]] == [_MERGED.isoformat()]

    def test_a_merged_ticket_whose_merge_requests_are_carded_closes_on_their_last_merge(self) -> None:
        row = _merged_ticket(908)
        url = "https://gitlab.com/example-group/example-product/-/merge_requests/1"
        PullRequest.objects.create(ticket=row, url=url, state=PullRequest.State.MERGED)
        row.merge_extra(merge_into_dicts={MR_KEY: {url: {"merged_at": "2026-11-06T20:30:00+00:00"}}})

        with pytest.raises(CommandError, match="to 2026-11-06T20:30:00"):
            _annotate(row, "2026-11-06T20:00:00+00:00", _MERGED.isoformat())
        _annotate(row, "2026-11-06T20:00:00+00:00", "2026-11-06T20:30:00+00:00")

    def test_a_merged_ticket_whose_merge_request_is_not_carded_yet_closes_on_the_forge_merge_time(self) -> None:
        row = _merged_ticket(912)
        url = "https://gitlab.com/example-group/example-product/-/merge_requests/2"
        PullRequest.objects.create(ticket=row, url=url, state=PullRequest.State.MERGED)
        forge = FakeMergeRequest(url, state="merged", merged_at="2026-11-06T20:30:00+00:00")
        self.enterContext(mock.patch("teatree.scorecard.merge_time.request_at", return_value=forge))

        with pytest.raises(CommandError, match="to 2026-11-06T20:30:00"):
            _annotate(row, "2026-11-06T20:00:00+00:00", _MERGED.isoformat())
        _annotate(row, "2026-11-06T20:00:00+00:00", "2026-11-06T20:30:00+00:00")

    def test_a_merged_ticket_whose_merge_time_cannot_be_read_takes_no_wait_yet(self) -> None:
        row = _merged_ticket(913)
        url = "https://gitlab.com/example-group/example-product/-/merge_requests/3"
        PullRequest.objects.create(ticket=row, url=url, state=PullRequest.State.MERGED)
        unreadable = MergeRequestUnreadableError(url, "token")
        self.enterContext(mock.patch("teatree.scorecard.merge_time.request_at", side_effect=unreadable))

        with pytest.raises(CommandError, match=r"merge time .* cannot be read"):
            _annotate(row, "2026-11-06T20:00:00+00:00", "2026-11-06T20:10:00+00:00")

    def test_a_ticket_with_no_task_and_no_move_takes_no_wait(self) -> None:
        row = ticket(909)
        with pytest.raises(CommandError, match="has not started"):
            _annotate(row)

    def test_a_wait_overlapping_a_recorded_one_is_refused_and_a_disjoint_one_is_kept(self) -> None:
        row = _opened_ticket(910)
        _annotate(row)

        with pytest.raises(CommandError, match="overlaps the recorded wait"):
            _annotate(row, "2026-11-05T06:00:00+00:00", "2026-11-05T08:00:00+00:00")
        _annotate(row, _END, "2026-11-05T08:00:00+00:00")

        row.refresh_from_db()
        assert [entry["start"] for entry in row.extra[WAITS_KEY]] == [_START, _END]


class TestTheOverlapCheckAndTheWriteShareOneLock(TransactionTestCase):
    """No test transaction wraps this one, so only the command's own transaction can hold the ticket's lock."""

    def setUp(self) -> None:
        register_owner()
        self.enterContext(mock.patch("teatree.core.signals.fill_ticket_description", return_value=[]))

    def test_the_overlap_check_and_the_recorded_wait_run_inside_one_transaction(self) -> None:
        row = _opened_ticket(911)
        seen: list[tuple[str, bool, int]] = []
        check, merge = Command._check_no_overlap, Ticket.merge_extra

        def checked(locked: Ticket, start: dt.datetime, end: dt.datetime) -> None:
            seen.append(("check", connection.in_atomic_block, len(connection.savepoint_ids)))
            check(locked, start, end)

        def written(ticket: Ticket, **changes: object) -> None:
            seen.append(("write", connection.in_atomic_block, len(connection.savepoint_ids)))
            merge(ticket, **changes)

        with (
            mock.patch.object(Command, "_check_no_overlap", staticmethod(checked)),
            mock.patch.object(Ticket, "merge_extra", written),
        ):
            _annotate(row)

        [(_, checked_inside, depth), *writes] = seen
        assert checked_inside, "the overlap check must run inside the command's transaction"
        assert writes, "the wait is recorded"
        assert all(inside and level >= depth for _, inside, level in writes), seen
        row.refresh_from_db()
        assert [entry["start"] for entry in row.extra[WAITS_KEY]] == [_START]


@pytest.mark.django_db
class TestTheCardReadsTheAnnotation(_OwnerRegistered):
    def test_the_first_started_ticket_reads_76_percent_scored_with_its_pause_recorded(self) -> None:
        row = _first_started_ticket()

        before = build_ticket_card(row, merged_at=_MERGED, mr_cards=[])
        _annotate(row)
        row.refresh_from_db()
        after = build_ticket_card(row, merged_at=_MERGED, mr_cards=[])

        assert before.hours[CauseClass.EXTERNAL_OWNER] == pytest.approx(0.0)
        assert after.hours[CauseClass.EXTERNAL_OWNER] == pytest.approx(14.82, abs=0.01)
        assert after.scored_hours / after.elapsed_hours == pytest.approx(0.764, abs=0.005)
        assert before.scored_hours / before.elapsed_hours > 0.99
