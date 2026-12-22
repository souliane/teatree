"""Between 22:00 and 08:00 only a card that blocks a merge reaches a private chat; every other one waits.

The quiet hours hold only a card bound for one person's private chat, so these cards are routed to one colleague.

The owner's zone is the active schedule's, else the project's ``TIME_ZONE``, so a window in the wrong zone would
hold the window two hours off.
"""

import datetime as dt
import zoneinfo
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase, override_settings

from teatree.core import notify as notify_module
from teatree.core.models import ConfigSetting, DeferredQuestion, ModeSchedule, PullRequest, Session, Ticket
from teatree.core.notify_question_drains import (
    drain_deferred_questions,
    drain_unmirrored_deferred_questions,
    owner_quiet_now,
    reask_escalated_questions,
)
from teatree.loop.preset_resolution import ACTIVE_SCHEDULE_SETTING
from tests._owner_channel import OWNER_DECISION, colleague_routed

_PARIS = zoneinfo.ZoneInfo("Europe/Paris")
_CHANNEL = "D0DEMOOWNER"
_DAYS = ("2026-10-12", "2026-03-29", "2026-10-25")

pytestmark = pytest.mark.real_quiet_hours


@pytest.fixture(autouse=True)
def _routed_to_one_colleague() -> Iterator[None]:
    with colleague_routed():
        yield


def _paris(day: str, hour: int, minute: int) -> dt.datetime:
    year, month, date = map(int, day.split("-"))
    return dt.datetime(year, month, date, hour, minute, tzinfo=_PARIS)


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.open_dm.return_value = _CHANNEL
    backend.post_message.return_value = {"ok": True, "ts": "1800000000.000100"}
    backend.get_permalink.return_value = "https://acme.slack.example/archives/D0DEMOOWNER/p1800000000000100"
    return backend


def _at(moment: dt.datetime) -> AbstractContextManager[object]:
    return patch("django.utils.timezone.now", return_value=moment.astimezone(dt.UTC))


def _paris_schedule() -> None:
    ModeSchedule.objects.create(name="standard", timezone="Europe/Paris")
    ConfigSetting.objects.set_value(ACTIVE_SCHEDULE_SETTING, "standard")


def _mirrored(moment: dt.datetime) -> DeferredQuestion:
    posted_at = moment - dt.timedelta(hours=3)
    session = Session.objects.create(ticket=Ticket.objects.create(), agent_id="coding")
    row = DeferredQuestion.record(
        "Can I ship the widgets?",
        slack_channel=_CHANNEL,
        slack_ts=f"{posted_at.timestamp():.6f}",
        task_session=session,
        **OWNER_DECISION,
    )
    DeferredQuestion.objects.filter(pk=row.pk).update(created_at=posted_at)
    return row


def _first_card(question: str, *, live_pr: bool) -> DeferredQuestion:
    ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.CODED)
    if live_pr:
        PullRequest.objects.create(
            ticket=ticket, url=f"https://acme.example/repo/pull/{ticket.pk}", repo="acme/repo", iid=str(ticket.pk)
        )
    session = Session.objects.create(ticket=ticket, agent_id="coding")
    return DeferredQuestion.record(question, task_session=session, **OWNER_DECISION)


def _every_send(moment: dt.datetime) -> list[Callable[[MagicMock], object]]:
    return [
        lambda backend: drain_unmirrored_deferred_questions(user_id="U0DEMOOWNER", backend=backend),
        lambda backend: drain_deferred_questions(user_id="U0DEMOOWNER", backend=backend),
        lambda backend: reask_escalated_questions(user_id="U0DEMOOWNER", backend=backend, now=moment),
    ]


class _QuietHours(TestCase):
    def _assert_the_night_sends_only_the_card_that_blocks_a_merge(self, moment: dt.datetime) -> None:
        held = _first_card("Can I archive the logs?", live_pr=False)
        urgent = _first_card("Can I ship the fix?", live_pr=True)
        _mirrored(moment)
        for index, send in enumerate(_every_send(moment)):
            backend = _backend()
            with _at(moment), patch.object(notify_module, "messaging_from_overlay", return_value=backend):
                send(backend)
            if index == 0:
                backend.post_message.assert_called_once()
                assert "ship the fix" in backend.post_message.call_args.kwargs["text"]
            else:
                backend.post_message.assert_not_called()
        held.refresh_from_db()
        assert held.is_pending
        assert not held.slack_ts
        urgent.refresh_from_db()
        assert urgent.slack_ts

    def _assert_the_first_post_goes_out_at(self, moment: dt.datetime) -> None:
        row = _first_card("Can I archive the logs?", live_pr=False)
        backend = _backend()
        with _at(moment), patch.object(notify_module, "messaging_from_overlay", return_value=backend):
            drain_unmirrored_deferred_questions(user_id="U0DEMOOWNER", backend=backend)
        backend.post_message.assert_called_once()
        row.refresh_from_db()
        assert row.slack_ts

    def _assert_a_card_held_at_night_goes_out_at_eight(self, day: str) -> None:
        row = _first_card("Can I archive the logs?", live_pr=False)
        for moment, posts in ((_paris(day, 3, 0), 0), (_paris(day, 7, 59), 0), (_paris(day, 8, 0), 1)):
            backend = _backend()
            with _at(moment), patch.object(notify_module, "messaging_from_overlay", return_value=backend):
                drain_unmirrored_deferred_questions(user_id="U0DEMOOWNER", backend=backend)
            assert backend.post_message.call_count == posts, moment
        row.refresh_from_db()
        assert row.slack_ts


class TestWithTheScheduleInParis(_QuietHours):
    def setUp(self) -> None:
        _paris_schedule()

    def test_only_a_card_that_blocks_a_merge_is_sent_between_22_00_and_08_00_paris_time(self) -> None:
        for day in _DAYS:
            for hour, minute in ((23, 30), (7, 59), (22, 0), (3, 0)):
                with self.subTest(day=day, at=f"{hour}:{minute:02d}"):
                    DeferredQuestion.objects.all().delete()
                    self._assert_the_night_sends_only_the_card_that_blocks_a_merge(_paris(day, hour, minute))

    def test_a_card_held_at_night_goes_out_in_the_first_drain_at_08_00_paris_time(self) -> None:
        for day in _DAYS:
            with self.subTest(day=day):
                DeferredQuestion.objects.all().delete()
                self._assert_a_card_held_at_night_goes_out_at_eight(day)

    def test_the_first_post_goes_out_at_08_00_paris_time(self) -> None:
        for day in _DAYS:
            with self.subTest(day=day):
                DeferredQuestion.objects.all().delete()
                self._assert_the_first_post_goes_out_at(_paris(day, 8, 0))

    def test_the_first_post_goes_out_at_21_59_paris_time(self) -> None:
        for day in _DAYS:
            with self.subTest(day=day):
                DeferredQuestion.objects.all().delete()
                self._assert_the_first_post_goes_out_at(_paris(day, 21, 59))


@override_settings(TIME_ZONE="Europe/Paris")
class TestWithNoScheduleTheWindowIsTheProjectZone(_QuietHours):
    def test_only_a_card_that_blocks_a_merge_is_sent_between_22_00_and_08_00_paris_time(self) -> None:
        for day in _DAYS:
            for hour, minute in ((23, 30), (7, 59)):
                with self.subTest(day=day, at=f"{hour}:{minute:02d}"):
                    DeferredQuestion.objects.all().delete()
                    self._assert_the_night_sends_only_the_card_that_blocks_a_merge(_paris(day, hour, minute))

    def test_the_first_post_goes_out_at_08_00_paris_time(self) -> None:
        for day in _DAYS:
            with self.subTest(day=day):
                DeferredQuestion.objects.all().delete()
                self._assert_the_first_post_goes_out_at(_paris(day, 8, 0))

    def test_the_project_zone_sets_the_window(self) -> None:
        """23:30 UTC in summer is 01:30 in Paris (quiet), 06:30 UTC is 08:30 (open); a UTC window says the reverse."""
        with _at(dt.datetime(2026, 10, 12, 6, 30, tzinfo=dt.UTC)):
            assert owner_quiet_now() is False
        with _at(dt.datetime(2026, 10, 12, 23, 30, tzinfo=dt.UTC)):
            assert owner_quiet_now() is True


class TestAZoneTheScheduleNamesWins(TestCase):
    def test_a_schedule_in_another_zone_moves_the_window(self) -> None:
        ModeSchedule.objects.create(name="standard", timezone="America/New_York")
        ConfigSetting.objects.set_value(ACTIVE_SCHEDULE_SETTING, "standard")

        with _at(dt.datetime(2026, 10, 12, 10, 0, tzinfo=dt.UTC)):  # 06:00 New York (quiet), 12:00 Paris (open)
            assert owner_quiet_now() is True
        with _at(dt.datetime(2026, 10, 12, 22, 0, tzinfo=dt.UTC)):  # 18:00 New York (open), 00:00 Paris (quiet)
            assert owner_quiet_now() is False

    @override_settings(TIME_ZONE="Europe/Paris")
    def test_an_invalid_schedule_zone_falls_back_to_the_project_zone(self) -> None:
        ModeSchedule.objects.create(name="standard", timezone="Not/AZone")
        ConfigSetting.objects.set_value(ACTIVE_SCHEDULE_SETTING, "standard")

        with _at(_paris("2026-10-12", 23, 30)):
            assert owner_quiet_now() is True
