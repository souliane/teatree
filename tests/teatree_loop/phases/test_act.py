"""Tests for ``teatree.loop.phases.act`` — dispatch + mechanical + persist."""

import datetime as dt
import logging
from unittest import mock

import django.test
import pytest
from django.db import DatabaseError

from teatree.brief_fencing.untrusted_text import unfenced
from teatree.core.models import Task, Ticket
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.loop.phases.act import act_phase
from teatree.loop.red_set_surface import MainRead
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.tick import TickReport


def _report(signals: list[ScanSignal]) -> TickReport:
    return TickReport(started_at=dt.datetime(2026, 6, 2, tzinfo=dt.UTC), signals=signals)


def test_act_phase_dispatches_signals_into_actions() -> None:
    report = _report([ScanSignal(kind="my_pr.open", summary="PR open")])
    act_phase(report)
    assert any(a.kind == "statusline" for a in report.actions)


def test_an_expected_collection_failure_is_logged_and_the_tick_dispatches(caplog: pytest.LogCaptureFixture) -> None:
    report = _report([ScanSignal(kind="my_pr.open", summary="PR open")])
    with mock.patch("teatree.loop.manual_pr_reconcile._scanned_prs", side_effect=ValueError("could not collect")):
        act_phase(report)

    assert any(a.kind == "statusline" for a in report.actions)
    assert any(
        record.levelno >= logging.WARNING and record.exc_info and str(record.exc_info[1]) == "could not collect"
        for record in caplog.records
    )


def test_an_unexpected_collection_failure_reaches_tick_recovery() -> None:
    with (
        mock.patch("teatree.loop.manual_pr_reconcile._scanned_prs", side_effect=TypeError("invalid collector")),
        pytest.raises(TypeError, match="invalid collector"),
    ):
        act_phase(_report([]))


def test_act_phase_runs_mechanical_handler_and_captures_its_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from teatree.loop import mechanical

    def boom(_payload: dict) -> None:
        msg = "handler exploded"
        raise RuntimeError(msg)

    monkeypatch.setitem(mechanical.HANDLERS, "ticket_completion", boom)
    report = _report(
        [ScanSignal(kind="ticket.completion_detected", summary="ready", payload={"ticket_id": 42})],
    )
    act_phase(report)
    assert any("handler exploded" in msg for msg in report.errors.values())


def test_act_phase_captures_persist_failure_instead_of_raising(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_actions: object, *, errors: object = None) -> None:
        msg = "persistence down"
        raise RuntimeError(msg)

    monkeypatch.setattr("teatree.loop.persistence.persist_agent_actions", boom)
    report = _report([ScanSignal(kind="my_pr.open", summary="x")])
    act_phase(report)
    assert "persistence down" in report.errors["dispatch_persist"]


class TestActPhaseReconcilesManualPrs(django.test.TestCase):
    """The tick links a merge request opened outside the ship before it acts on it."""

    def test_act_phase_reconciles_manual_prs_into_rows(self) -> None:
        from teatree.core.models import PullRequest, Ticket

        Ticket.objects.create(
            overlay="t3-teatree",
            issue_url="https://github.com/souliane/teatree/issues/855",
            state="work_started",
        )
        url = "https://github.com/souliane/teatree/pull/370"

        act_phase(
            _report(
                [
                    ScanSignal(
                        kind="my_pr.open",
                        summary="PR #370",
                        payload={"url": url, "iid": 370, "raw": {"description": "Closes #855"}},
                    )
                ]
            )
        )

        assert PullRequest.objects.filter(url=url).count() == 1


class TestSweepSkipLedgerWiring(django.test.TestCase):
    """The tick's act phase is where a sweep skip becomes a durable streak."""

    def test_act_phase_folds_sweep_skips_into_the_streak_ledger(self) -> None:
        from teatree.core.models import SweepSkipStreak

        report = _report(
            [
                ScanSignal(
                    kind="pr_sweep.skip",
                    summary="o/r#7 skip (ci_pending)",
                    payload={"slug": "o/r", "pr_id": 7, "decision": "skip", "reason": "ci_pending"},
                ),
            ],
        )
        act_phase(report)

        assert SweepSkipStreak.objects.get(slug="o/r", pr_id=7).tick_count == 1

    def test_a_failing_ledger_is_named_in_the_report_and_the_tick_goes_on(self) -> None:
        report = _report(
            [
                ScanSignal(
                    kind="pr_sweep.skip",
                    summary="o/r#7 skip (ci_red)",
                    payload={"slug": "o/r", "pr_id": 7, "decision": "skip", "reason": "ci_red"},
                ),
            ],
        )

        with mock.patch("teatree.loop.pr_sweep_skip_surface._observe", side_effect=RuntimeError("ledger down")):
            act_phase(report)

        assert report.errors["pr_sweep_skip_ledger"] == "RuntimeError: ledger down"


def test_a_failing_own_merge_request_record_is_named_in_the_report_and_the_tick_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(_signals: object) -> None:
        msg = "table gone"
        raise DatabaseError(msg)

    monkeypatch.setattr("teatree.loop.phases.act.record_own_mr_status", boom)
    report = _report([ScanSignal(kind="my_pr.open", summary="x")])

    act_phase(report)

    assert report.errors["own_mr_status"] == "DatabaseError: table gone"


class TestRedSetWiring(django.test.TestCase):
    """The tick's act phase is where per-PR sweep signals become ONE set-level claim."""

    @staticmethod
    def _red(pr_id: int, failing: str) -> ScanSignal:
        return ScanSignal(
            kind="pr_sweep.skip",
            summary=f"o/r#{pr_id} skip (ci_red)",
            payload={
                "slug": "o/r",
                "pr_id": pr_id,
                "decision": "skip",
                "reason": "ci_red",
                "overlay": "t3-teatree",
                "url": f"https://github.com/o/r/pull/{pr_id}",
                "failing_required": [failing],
                "base_current": True,
            },
        )

    def test_act_phase_announces_a_board_inheriting_mains_red(self) -> None:
        announced: list[str] = []

        with (
            mock.patch(
                "teatree.loop.red_set_surface._default_main_checks", return_value=MainRead(frozenset({"shard-a"}))
            ),
            mock.patch(
                "teatree.loop.red_set_surface._default_notify",
                side_effect=lambda **kwargs: announced.append(str(kwargs["text"])),
            ),
        ):
            act_phase(_report([self._red(7, "shard-a"), self._red(8, "shard-a")]))

        assert len(announced) == 1
        assert "main-red" in announced[0]

    def test_act_phase_says_nothing_for_a_disjoint_board_on_a_green_main(self) -> None:
        announced: list[str] = []

        with (
            mock.patch("teatree.loop.red_set_surface._default_main_checks", return_value=MainRead(frozenset())),
            mock.patch(
                "teatree.loop.red_set_surface._default_notify",
                side_effect=lambda **kwargs: announced.append(str(kwargs["text"])),
            ),
        ):
            act_phase(_report([self._red(7, "shard-a"), self._red(8, "shard-b")]))

        assert announced == []

    def test_act_phase_says_nothing_when_the_reds_share_a_cause(self) -> None:
        announced: list[str] = []

        with (
            mock.patch("teatree.loop.red_set_surface._default_main_checks", return_value=MainRead(frozenset())),
            mock.patch(
                "teatree.loop.red_set_surface._default_notify",
                side_effect=lambda **kwargs: announced.append(str(kwargs["text"])),
            ),
        ):
            act_phase(_report([self._red(7, "shard-a"), self._red(8, "shard-a")]))

        assert announced == []


class TestRedDefaultBranchRepair(django.test.TestCase):
    """A red default branch gets one repair task per red head, read from the same pipeline the red set reads."""

    @staticmethod
    def _tick(*, status: str, head: str, source: str = "push") -> None:
        signal = ScanSignal(
            kind="pr_sweep.skip",
            summary="o/r#7 skip (ci_red)",
            payload={
                "slug": "o/r",
                "pr_id": 7,
                "decision": "skip",
                "reason": "ci_red",
                "overlay": "t3-teatree",
                "url": "https://gitlab.com/o/r/-/merge_requests/7",
                "failing_required": ["pipeline"],
                "base_current": True,
            },
        )
        token = ForgeTokenResolution("gitlab_token", "t3-teatree", ForgeTokenState.TOKEN, token="test-token")
        with (
            mock.patch("teatree.forge_credentials.resolve_named_overlay_token", return_value=token),
            mock.patch("teatree.loop.red_set_surface.gitlab_api_for", return_value=object()),
            mock.patch(
                "teatree.loop.red_set_surface.latest_pipeline",
                return_value={"ref": "main", "source": source, "status": status, "sha": head},
            ),
            mock.patch("teatree.loop.red_set_surface._default_notify"),
        ):
            act_phase(_report([signal]))

    @staticmethod
    def _repairs() -> list[tuple[str, int]]:
        tickets = Ticket.objects.filter(issue_url__startswith="default-branch-red://o/r/").order_by("pk")
        return [(ticket.issue_url.rsplit("/", 1)[-1], ticket.tasks.count()) for ticket in tickets]

    def test_a_failed_scheduled_lane_on_the_default_branch_queues_no_repair(self) -> None:
        self._tick(status="failed", head="c" * 40, source="schedule")

        assert self._repairs() == []

    def test_one_repair_per_red_head_and_none_while_one_is_open_or_the_branch_is_green(self) -> None:
        first, second = "a" * 40, "b" * 40

        self._tick(status="failed", head=first)
        self._tick(status="failed", head=first)
        self._tick(status="failed", head=second)
        assert self._repairs() == [(first, 1)]

        Task.objects.filter(ticket__issue_url__startswith="default-branch-red://o/r/").update(
            status=Task.Status.COMPLETED
        )
        self._tick(status="success", head=second)
        assert self._repairs() == [(first, 1)]

        self._tick(status="failed", head=second)
        assert self._repairs() == [(first, 1), (second, 1)]
        reason = Task.objects.get(ticket__issue_url=f"default-branch-red://o/r/{second}").execution_reason
        assert "o/r" in unfenced(reason)
        assert unfenced(reason) != reason
