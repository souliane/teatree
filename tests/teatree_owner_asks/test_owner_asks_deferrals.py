"""The tick reads a deferral on its due day: untouched before, closed when its check passed, else one worker."""

import datetime as dt
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch

import httpx

from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.core.models import ConfigSetting, Task
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.loop.scanners.self_update_ci import CiVerdict, ForgeMainCiStatus
from teatree.ops.models.owner_ask import OwnerAsk
from teatree.ops.models.owner_ask_dispatch import OwnerAskDispatch, OwnerAskDispatchManager
from teatree.ops.models.owner_ask_values import Obligation
from teatree.ops.models.owner_ask_vocabulary import Actor, AskOrigin, AskState, EventKind, RefKind
from teatree.owner_asks.dispatch import tick
from teatree.owner_asks.obligations import raise_obligation
from teatree.owner_asks.owner_ask_settings import LOOP_ENABLED, TICK_CAP
from teatree.owner_asks.report import build as build_status
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._owner_ask_kit import OwnerWithTheLoopOnTestCase

DUE = dt.date(2026, 11, 25)
THE_DAY_BEFORE = dt.datetime(2026, 11, 24, 23, 0, tzinfo=dt.UTC)
THE_DUE_DAY = dt.datetime(2026, 11, 25, 9, 0, tzinfo=dt.UTC)
THE_DAY_AFTER = dt.datetime(2026, 11, 26, 9, 0, tzinfo=dt.UTC)
RAISED_A_WEEK_EARLY = dt.datetime(2026, 11, 18, 9, 0, tzinfo=dt.UTC)
WEEK_WATCH = "Watch the default branch CI for a week after the disk guard change."


def _week_watch(key: str = "peer:t3-teatree:week-watch", *, condition: str = "default_branch_green") -> OwnerAsk:
    return raise_obligation(
        Obligation(
            origin=AskOrigin.PEER,
            requester="coordinator",
            key=key,
            what=f"{WEEK_WATCH} ({key})",
            why="A red main would hide behind a green merge request.",
            due=DUE,
            condition=condition,
            condition_args={"repo": "/srv/example-factory"} if condition else {},
        )
    )


def _week_watch_raised_a_week_early() -> OwnerAsk:
    ask = _week_watch()
    OwnerAsk.objects.filter(pk=ask.pk).update(created_at=RAISED_A_WEEK_EARLY, last_evidence_at=RAISED_A_WEEK_EARLY)
    return ask


MERGE_REQUEST = "https://gitlab.com/example-group/tooling/example-factory/-/merge_requests/9"
_READ_ACCESS = "fixture-read-access"
THE_FORGE_READ = ForgeTokenResolution(
    credential="gitlab_token", overlay_name=FACTORY_OVERLAY, state=ForgeTokenState.TOKEN, token=_READ_ACCESS
)


def _deployed_read_back_row(key: str) -> OwnerAsk:
    return raise_obligation(
        Obligation(
            origin=AskOrigin.PEER,
            requester="coordinator",
            key=key,
            what=f"Confirm the merge is deployed ({key})",
            why="A merge that never reached the worker is not a delivery.",
            due=DUE,
            condition="merged_deployed_read_back",
            condition_args={"url": MERGE_REQUEST},
        )
    )


@contextmanager
def _the_forge_refuses_the_compare(failure: Exception) -> Iterator[None]:
    with (
        patch("teatree.owner_asks.conditions.current_generation", return_value="d" * 40),
        patch("teatree.owner_asks.conditions.resolve_url_token", return_value=THE_FORGE_READ),
        patch(
            "teatree.owner_asks.conditions.read_merge_request",
            return_value={"state": "merged", "merge_commit_sha": "c" * 40},
        ),
        patch("teatree.owner_asks.conditions.trusted_forge_base", return_value="https://gitlab.com/api/v4"),
        patch.object(GitLabHTTPClient, "get_json", side_effect=failure),
    ):
        yield


def _main_ci(verdict: CiVerdict):
    return patch.object(ForgeMainCiStatus, "verdict", return_value=verdict)


class TestADeferralWaitsForItsDueDay(OwnerWithTheLoopOnTestCase):
    def test_before_its_day_it_is_not_checked_not_given_a_worker_and_not_touched(self) -> None:
        ask = _week_watch()
        events_before = ask.events.count()

        with _main_ci(CiVerdict.GREEN) as read:
            report = tick(THE_DAY_BEFORE)

        ask.refresh_from_db()
        read.assert_not_called()
        assert (report.dispatched, report.closed, ask.state, ask.events.count()) == ([], [], "asked", events_before)
        assert not Task.objects.exists()

    def test_the_week_before_its_day_is_no_idle_time_so_it_is_not_stale_on_its_day(self) -> None:
        ask = _week_watch_raised_a_week_early()

        with _main_ci(CiVerdict.RED):
            report = tick(THE_DUE_DAY)

        ask.refresh_from_db()
        assert (report.requeued, ask.generation, ask.events.filter(kind=EventKind.STALE).count()) == ([], 0, 0)
        assert not build_status(THE_DUE_DAY).needs_attention

    def test_a_day_after_its_day_with_no_evidence_it_is_stale_like_any_ask(self) -> None:
        ask = _week_watch_raised_a_week_early()

        with _main_ci(CiVerdict.RED):
            report = tick(THE_DAY_AFTER)

        assert report.requeued == [ask.pk]
        assert build_status(THE_DAY_AFTER).document["asks"][0]["stale"] == "no evidence for 24h"


class TestADeferralClosesWhenItsCheckPasses(OwnerWithTheLoopOnTestCase):
    def test_a_green_default_branch_on_its_day_closes_it_by_the_loop_with_the_read_back_and_starts_no_worker(
        self,
    ) -> None:
        ask = _week_watch()

        with _main_ci(CiVerdict.GREEN):
            report = tick(THE_DUE_DAY)

        ask.refresh_from_db()
        closing = ask.events.filter(kind=EventKind.TRANSITION, to_state=AskState.ACKNOWLEDGED).get()
        assert (report.closed, report.dispatched, ask.state) == ([ask.pk], [], AskState.ACKNOWLEDGED)
        assert (closing.actor, closing.ref_kind, closing.ref, closing.observed) == (
            Actor.LOOP,
            RefKind.CONDITION,
            "default_branch_green",
            "default branch CI green",
        )
        assert not Task.objects.exists()

    def test_a_reminder_that_names_no_check_is_never_closed_by_the_tick(self) -> None:
        ask = _week_watch("peer:t3-teatree:reminder", condition="")

        report = tick(THE_DUE_DAY)

        ask.refresh_from_db()
        assert (report.closed, ask.state) == ([], AskState.ASKED)


class TestAForgeThatRefusesTheReadStopsNoOtherRow(OwnerWithTheLoopOnTestCase):
    def _tick_while(self, failure: Exception) -> tuple[int, list[int], list[int]]:
        ask, other = _deployed_read_back_row("peer:t3-teatree:deployed"), _week_watch()
        with _main_ci(CiVerdict.RED), _the_forge_refuses_the_compare(failure):
            report = tick(THE_DUE_DAY)
        assert other.pk in report.dispatched
        return ask.pk, report.closed, report.dispatched

    def test_a_compare_the_forge_answers_with_an_error_status_leaves_the_row_open_and_gives_it_a_worker(self) -> None:
        request = httpx.Request("GET", "https://gitlab.com/api/v4/compare")
        refusal = httpx.HTTPStatusError(
            "404 Ref Not Found", request=request, response=httpx.Response(404, request=request)
        )

        pk, closed, dispatched = self._tick_while(refusal)

        assert (closed, pk in dispatched) == ([], True)

    def test_a_compare_that_never_reached_the_forge_leaves_the_row_open_and_gives_it_a_worker(self) -> None:
        pk, closed, dispatched = self._tick_while(httpx.ConnectError("no route to the forge"))

        assert (closed, pk in dispatched) == ([], True)


class TestAnOverdueDeferralGetsOneWorker(OwnerWithTheLoopOnTestCase):
    def test_a_red_default_branch_on_its_day_starts_one_worker_that_is_told_why_and_what_the_check_read(self) -> None:
        ask = _week_watch()

        with _main_ci(CiVerdict.RED):
            first, second = tick(THE_DUE_DAY), tick(THE_DUE_DAY + dt.timedelta(hours=1))

        ask.refresh_from_db()
        [worker] = Task.objects.all()
        assert (first.dispatched, second.dispatched, ask.task_id) == ([ask.pk], [], worker.pk)
        assert "A red main would hide behind a green merge request." in worker.execution_reason
        assert "default branch CI red" in worker.execution_reason
        assert "default_branch_green" in worker.execution_reason

    def test_a_check_that_could_not_be_read_never_passes_so_the_overdue_row_gets_its_worker(self) -> None:
        ask = _week_watch()

        with _main_ci(CiVerdict.UNKNOWN):
            report = tick(THE_DUE_DAY)

        assert (report.closed, report.dispatched) == ([], [ask.pk])

    def test_a_reminder_with_no_check_gets_its_worker_on_its_day(self) -> None:
        ask = _week_watch("peer:t3-teatree:reminder", condition="")

        report = tick(THE_DUE_DAY)

        assert report.dispatched == [ask.pk]

    def test_the_read_is_recorded_once_per_change_and_is_no_progress_for_the_stale_clock(self) -> None:
        ask = _week_watch()

        with _main_ci(CiVerdict.RED):
            tick(THE_DUE_DAY)
            tick(THE_DUE_DAY + dt.timedelta(hours=1))

        reads = list(ask.events.filter(kind=EventKind.CONDITION_READ).values_list("observed", flat=True))
        assert reads == ["default branch CI red"]


class TestTheTickStartsNoMoreWorkersThanItsCap(OwnerWithTheLoopOnTestCase):
    def _cap(self, cap: int) -> None:
        ConfigSetting.objects.set_value("overlays", {FACTORY_OVERLAY: {LOOP_ENABLED: True, TICK_CAP: cap}})

    def test_cap_plus_two_overdue_rows_start_cap_workers_and_the_next_tick_the_rest(self) -> None:
        self._cap(3)
        asks = [_week_watch(f"peer:t3-teatree:watch-{number}", condition="") for number in range(5)]

        first, second, third = tick(THE_DUE_DAY), tick(THE_DUE_DAY), tick(THE_DUE_DAY)

        assert (len(first.dispatched), len(second.dispatched), len(third.dispatched)) == (3, 2, 0)
        assert sorted([*first.dispatched, *second.dispatched]) == sorted(ask.pk for ask in asks)

    def test_a_row_closed_by_its_check_uses_none_of_the_cap(self) -> None:
        self._cap(1)
        done = _week_watch("peer:t3-teatree:done")
        waiting = _week_watch("peer:t3-teatree:waiting", condition="")

        with _main_ci(CiVerdict.GREEN):
            report = tick(THE_DUE_DAY)

        assert (report.closed, report.dispatched) == ([done.pk], [waiting.pk])


class TestOneRowThatCannotStartDoesNotStarveTheOthers(OwnerWithTheLoopOnTestCase):
    def test_the_failure_is_named_in_the_report_and_every_other_row_still_gets_its_worker(self) -> None:
        broken = _week_watch("peer:t3-teatree:broken", condition="")
        fine = _week_watch("peer:t3-teatree:fine", condition="")
        real_enqueue = OwnerAskDispatchManager.enqueue

        def enqueue(manager: OwnerAskDispatchManager, ask: OwnerAsk) -> OwnerAskDispatch | None:
            if ask.pk == broken.pk:
                message = "the worker row cannot be written"
                raise RuntimeError(message)
            return real_enqueue(manager, ask)

        with patch.object(OwnerAskDispatchManager, "enqueue", enqueue):
            report = tick(THE_DUE_DAY)

        assert report.dispatched == [fine.pk]
        assert any(f"ask:{broken.pk}" in line and "cannot be written" in line for line in report.unreadable)
