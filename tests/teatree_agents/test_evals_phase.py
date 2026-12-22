"""The evals loop's task runs the eval CLI once per commit in full, records the run and reports a red or empty run once."""

import datetime as dt
from collections.abc import Callable
from subprocess import CompletedProcess, TimeoutExpired
from unittest.mock import Mock, patch

import pytest
from django.test import TestCase

from teatree.agents.evals_phase import FULL_RUN_ARGS, RED_FINGERPRINT, SMOKE_RUN_ARGS, _run_child, lane_args
from teatree.core.deterministic_phases import run_deterministic_phase
from teatree.core.modelkit.task_failure_taxonomy import EVAL_MEASUREMENT_ABSENT_MARKER
from teatree.core.models import EvalRunRecord, EvalVerdict, KnownIssue, Session, Task, Ticket
from teatree.token_report import EvalReserveDecision

_PHASE = "teatree.agents.evals_phase"
_MONDAY = dt.date(2026, 11, 30)
_SHA = "a" * 40


class _Child:
    def __init__(self, record: Callable[[], None], returncode: int = 0) -> None:
        self._record = record
        self.returncode: int | None = None
        self._exit = returncode
        self.pid = 4242

    def communicate(self, *, timeout: float | None = None) -> tuple[str, str]:
        self._record()
        self.returncode = self._exit
        return "", ""


class TestScheduledEvalTask(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(overlay="t3-teatree", issue_url="eval-local://t3-teatree")
        self._next_task()
        self.reserve = EvalReserveDecision(met=True)
        self.paid_route_open = False
        for target, reader in (
            ("local_eval_reserve_decision", lambda: self.reserve),
            ("metered_route_allowed", lambda *_, **__: self.paid_route_open),
        ):
            patcher = patch(f"{_PHASE}.{target}", side_effect=reader)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _next_task(self) -> None:
        session = Session.objects.create(ticket=self.ticket, agent_id="evals-t3-teatree")
        self.task = Task.objects.create(ticket=self.ticket, session=session, phase="evals")
        self.suite = f"{EvalRunRecord.LOCAL_SUITE_PREFIX}{self.task.pk}"

    @staticmethod
    def _catalog(argv: list[str], **_: object) -> CompletedProcess[str]:
        return CompletedProcess(argv, 0, "alpha\nbeta\n", "")

    def _record(self, verdicts: dict[str, str]) -> Callable[[], None]:
        def record() -> None:
            run = EvalRunRecord.objects.create(model="claude", suite=self.suite)
            for name, verdict in verdicts.items():
                run.record_scenario(scenario_name=name, verdict=verdict)

        return record

    def _run(
        self, child: _Child, *, lane: tuple[str, ...] | None = SMOKE_RUN_ARGS
    ) -> tuple[dict[str, str] | None, Mock, list[list[str]]]:
        spawned: list[list[str]] = []
        prefix = EvalRunRecord.FULL_SUITE_PREFIX if lane == FULL_RUN_ARGS else EvalRunRecord.LOCAL_SUITE_PREFIX
        self.suite = f"{prefix}{self.task.pk}"

        def spawn(argv: list[str], **_: object) -> _Child:
            spawned.append(argv)
            return child

        with (
            patch(f"{_PHASE}.run_allowed_to_fail", side_effect=self._catalog),
            patch(f"{_PHASE}.spawn_session_leader", side_effect=spawn),
            patch(f"{_PHASE}.notify_user_outcome") as notify,
            patch(f"{_PHASE}.lane_args", return_value=lane),
        ):
            outcome = run_deterministic_phase(self.task)
        return outcome, notify, spawned

    def test_the_weekly_full_run_reports_its_green_result_to_the_admins(self) -> None:
        outcome, notify, _ = self._run(
            _Child(self._record({"alpha": EvalVerdict.PASS, "beta": EvalVerdict.PASS})), lane=FULL_RUN_ARGS
        )

        assert outcome is not None
        notify.assert_called_once()
        assert notify.call_args.args[0].startswith("Behavioral evals green: ")
        assert notify.call_args.kwargs["options"].factory_wide is True

    def test_a_green_smoke_run_completes_the_task_and_sends_nothing(self) -> None:
        outcome, notify, spawned = self._run(
            _Child(self._record({"alpha": EvalVerdict.PASS, "beta": EvalVerdict.PASS}))
        )

        assert outcome is not None
        assert outcome["exit_code"] == "0"
        assert spawned[0][:6] == ["t3", "eval", "run", "--backend", "api", "--local"]
        assert "--persist" in spawned[0]
        notify.assert_not_called()
        assert not KnownIssue.objects.filter(fingerprint=RED_FINGERPRINT, resolved_at__isnull=True).exists()

    def test_subscription_logins_come_first_and_the_api_key_takes_over_once_they_are_out(self) -> None:
        _, _, on_plans = self._run(_Child(self._record({"alpha": EvalVerdict.PASS})))
        self._next_task()
        self.reserve = EvalReserveDecision(met=False, reason="all configured OAuth accounts are exhausted")
        self.paid_route_open = True
        _, _, on_keys = self._run(_Child(self._record({"alpha": EvalVerdict.PASS})))

        assert "--credential" not in on_plans[0]
        assert on_keys[0][-2:] == ["--credential", "api_key"]

    def test_a_closed_paid_order_never_pins_the_api_key(self) -> None:
        self.reserve = EvalReserveDecision(met=False, reason="all configured OAuth accounts are exhausted")
        _, _, spawned = self._run(_Child(self._record({"alpha": EvalVerdict.PASS})))

        assert "--credential" not in spawned[0]

    def test_a_red_run_is_reported_once_to_the_admin_channel_and_stays_open_in_health(self) -> None:
        outcome, notify, _ = self._run(_Child(self._record({"alpha": EvalVerdict.PASS, "beta": EvalVerdict.FAIL})))

        assert outcome is not None
        assert outcome["exit_code"] == "0"
        notify.assert_called_once()
        assert notify.call_args.kwargs["options"].factory_wide is True
        run = EvalRunRecord.objects.get(suite=self.suite)
        assert notify.call_args.kwargs["idempotency_key"] == f"evals-red:{run.pk}"
        issue = KnownIssue.objects.get(fingerprint=RED_FINGERPRINT, resolved_at__isnull=True)
        assert "1 failed" in issue.summary

    def test_a_later_green_run_closes_the_red_health_signal(self) -> None:
        self._run(_Child(self._record({"alpha": EvalVerdict.FAIL})))
        self._next_task()
        self._run(_Child(self._record({"alpha": EvalVerdict.PASS, "beta": EvalVerdict.PASS})))

        assert not KnownIssue.objects.filter(fingerprint=RED_FINGERPRINT, resolved_at__isnull=True).exists()

    def test_partial_smoke_keeps_the_coverage_owed_in_health(self) -> None:
        _, notify, _ = self._run(_Child(self._record({"alpha": EvalVerdict.PASS}), returncode=124))
        run = EvalRunRecord.objects.get(suite=self.suite)
        assert not run.is_complete
        assert KnownIssue.objects.open().filter(kind="evals").exists()
        notify.assert_called_once()
        assert "incomplete" in notify.call_args.args[0]

    def test_green_smoke_cannot_clear_a_full_run_failure_it_did_not_recheck(self) -> None:
        self._run(_Child(self._record({"alpha": EvalVerdict.PASS, "beta": EvalVerdict.FAIL})), lane=FULL_RUN_ARGS)
        self._next_task()
        with patch.object(self, "_catalog", return_value=CompletedProcess([], 0, "alpha\n", "")):
            self._run(_Child(self._record({"alpha": EvalVerdict.PASS})))
        assert KnownIssue.objects.open().filter(kind="evals").exists()
        self._next_task()
        self._run(_Child(self._record({"alpha": EvalVerdict.PASS, "beta": EvalVerdict.PASS})), lane=FULL_RUN_ARGS)
        assert not KnownIssue.objects.open().filter(kind="evals").exists()

    def test_a_later_failure_does_not_hide_unretested_scenarios_from_an_earlier_smoke(self) -> None:
        for name, verdict in (("alpha", EvalVerdict.FAIL), ("beta", EvalVerdict.FAIL), ("beta", EvalVerdict.PASS)):
            with patch.object(self, "_catalog", return_value=CompletedProcess([], 0, f"{name}\n", "")):
                self._run(_Child(self._record({name: verdict})))
            self._next_task()
        assert KnownIssue.objects.open().filter(kind="evals").exists()
        with patch.object(self, "_catalog", return_value=CompletedProcess([], 0, "alpha\n", "")):
            self._run(_Child(self._record({"alpha": EvalVerdict.PASS})))
        assert not KnownIssue.objects.open().filter(kind="evals").exists()

    def test_green_smoke_cannot_resolve_a_catalogue_failure_with_unknown_coverage(self) -> None:
        with patch.object(self, "_catalog", return_value=CompletedProcess([], 1, "", "catalogue unavailable")):
            self._run(_Child(lambda: None), lane=FULL_RUN_ARGS)
        self._next_task()
        self._run(_Child(self._record({"alpha": EvalVerdict.PASS, "beta": EvalVerdict.PASS})))
        assert KnownIssue.objects.open().filter(kind="evals").exists()
        self._next_task()
        self._run(_Child(self._record({"alpha": EvalVerdict.PASS, "beta": EvalVerdict.PASS})), lane=FULL_RUN_ARGS)
        assert not KnownIssue.objects.open().filter(kind="evals").exists()

    def test_an_unrelated_green_shard_reminds_until_acknowledged_and_a_new_incident_notifies(self) -> None:
        self._run(_Child(self._record({"alpha": EvalVerdict.PASS, "beta": EvalVerdict.FAIL})), lane=FULL_RUN_ARGS)
        issue = KnownIssue.objects.open().get(kind="evals")
        self._next_task()
        with patch.object(self, "_catalog", return_value=CompletedProcess([], 0, "alpha\n", "")):
            _, reminder, _ = self._run(_Child(self._record({"alpha": EvalVerdict.PASS})))
            reminder.assert_called_once()
            assert KnownIssue.objects.dismiss(issue.pk)
            self._next_task()
            _, quiet, _ = self._run(_Child(self._record({"alpha": EvalVerdict.PASS})))
            quiet.assert_not_called()
        self._next_task()
        _, quiet, _ = self._run(_Child(self._record({"beta": EvalVerdict.FAIL})))
        quiet.assert_not_called()
        self._next_task()
        self._run(_Child(self._record({"alpha": EvalVerdict.PASS, "beta": EvalVerdict.PASS})), lane=FULL_RUN_ARGS)
        self._next_task()
        _, new_alert, _ = self._run(_Child(self._record({"alpha": EvalVerdict.FAIL, "beta": EvalVerdict.PASS})))
        new_alert.assert_called_once()
        assert KnownIssue.objects.open().filter(kind="evals").exists()

    def test_an_already_measured_monday_reminds_about_an_unacknowledged_failure(self) -> None:
        self._run(_Child(self._record({"alpha": EvalVerdict.PASS, "beta": EvalVerdict.FAIL})), lane=FULL_RUN_ARGS)
        self._next_task()
        _, reminder, spawned = self._run(_Child(lambda: None), lane=None)
        assert not spawned
        reminder.assert_called_once()
        assert "failed" in reminder.call_args.args[0]

    def test_a_smoke_pass_cannot_clear_a_health_alert_whose_original_grades_are_gone(self) -> None:
        self._run(_Child(self._record({"alpha": EvalVerdict.PASS, "beta": EvalVerdict.FAIL})), lane=FULL_RUN_ARGS)
        EvalRunRecord.objects.filter(suite=self.suite).delete()
        self._next_task()
        self._run(_Child(self._record({"alpha": EvalVerdict.PASS, "beta": EvalVerdict.PASS})))
        assert KnownIssue.objects.open().filter(kind="evals").exists()
        self._next_task()
        self._run(_Child(self._record({"alpha": EvalVerdict.PASS, "beta": EvalVerdict.PASS})), lane=FULL_RUN_ARGS)
        assert not KnownIssue.objects.open().filter(kind="evals").exists()

    def test_a_run_that_records_nothing_fails_the_task_and_is_never_green(self) -> None:
        outcome, notify, _ = self._run(_Child(lambda: None, returncode=1))

        assert outcome is not None
        assert outcome["exit_code"] == "1"
        assert "measured nothing" in outcome["phase_error"]
        notify.assert_called_once()
        run = EvalRunRecord.objects.get(suite=self.suite)
        assert run.measured_nothing
        assert run.total == 2

    def test_a_full_run_cut_short_is_incomplete_and_is_reported_never_green(self) -> None:
        _, notify, _ = self._run(_Child(self._record({"alpha": EvalVerdict.PASS}), returncode=124), lane=FULL_RUN_ARGS)

        run = EvalRunRecord.objects.get(suite=self.suite)
        assert (run.total, run.executed, run.is_complete) == (2, 1, False)
        notify.assert_called_once()
        assert notify.call_args.args[0].startswith("Behavioral evals incomplete: ")

    def test_a_full_run_that_graded_every_scenario_is_the_complete_run_of_its_commit(self) -> None:
        self._run(_Child(self._record({"alpha": EvalVerdict.PASS, "beta": EvalVerdict.FAIL})), lane=FULL_RUN_ARGS)
        EvalRunRecord.objects.filter(suite=self.suite).update(git_sha=_SHA)

        complete = EvalRunRecord.objects.complete_full_run_on(_SHA)
        assert complete is not None
        assert complete.suite == self.suite

    def test_monday_on_a_commit_already_measured_whole_skips_the_run_and_spawns_nothing(self) -> None:
        _full_run(_SHA, {"alpha": EvalVerdict.PASS})
        with patch(f"{_PHASE}.current_generation", return_value=_SHA):
            outcome, notify, spawned = self._run(_Child(lambda: None), lane=None)

        assert outcome is not None
        assert outcome["exit_code"] == "0"
        assert spawned == []
        notify.assert_not_called()

    def test_an_unreadable_catalog_spawns_no_eval_and_reports_measured_nothing(self) -> None:
        def broken(argv: list[str], **_: object) -> CompletedProcess[str]:
            return CompletedProcess(argv, 2, "", "no catalog")

        with (
            patch(f"{_PHASE}.run_allowed_to_fail", side_effect=broken),
            patch(f"{_PHASE}.spawn_session_leader") as spawn,
            patch(f"{_PHASE}.notify_user_outcome") as notify,
        ):
            outcome = run_deterministic_phase(self.task)

        assert outcome is not None
        assert outcome["exit_code"] == "1"
        assert outcome["phase_error"].startswith(EVAL_MEASUREMENT_ABSENT_MARKER)
        assert "no catalog" in outcome["phase_error"]
        spawn.assert_not_called()
        notify.assert_called_once()


def _full_run(sha: str, verdicts: dict[str, str]) -> EvalRunRecord:
    run = EvalRunRecord.objects.create(model="claude", suite=f"{EvalRunRecord.FULL_SUITE_PREFIX}1", git_sha=sha)
    for name, verdict in verdicts.items():
        run.record_scenario(scenario_name=name, verdict=verdict)
    return run


_WEEK = [_MONDAY + dt.timedelta(days=offset) for offset in range(7)]


class TestCadenceShape(TestCase):
    def test_a_source_checkout_runs_the_full_baseline_on_monday_and_the_smoke_otherwise(self) -> None:
        assert [lane_args(day, "") for day in _WEEK] == [FULL_RUN_ARGS, *[SMOKE_RUN_ARGS] * 6]

    def test_a_commit_no_full_run_reached_gets_the_full_baseline_on_any_day(self) -> None:
        assert all(lane_args(day, _SHA) == FULL_RUN_ARGS for day in _WEEK)

    def test_a_commit_measured_whole_skips_monday_and_keeps_the_daily_smoke(self) -> None:
        _full_run(_SHA, {"alpha": EvalVerdict.PASS})

        assert [lane_args(day, _SHA) for day in _WEEK] == [None, *[SMOKE_RUN_ARGS] * 6]

    def test_a_red_but_whole_run_still_measured_the_commit(self) -> None:
        _full_run(_SHA, {"alpha": EvalVerdict.FAIL})

        assert lane_args(_MONDAY, _SHA) is None

    def test_a_lane_never_graded_leaves_the_commit_unmeasured(self) -> None:
        for reason in (
            "skipped: ANTHROPIC_API_KEY not resolvable",
            "skipped: claude binary not on PATH",
            "skipped: usage_limit_reached: subscription window reached",
        ):
            run = _full_run(_SHA, {"alpha": EvalVerdict.PASS})
            run.record_scenario(scenario_name="beta", verdict=EvalVerdict.SKIP, terminal_reason=reason)

            assert not run.is_complete
            assert lane_args(_MONDAY, _SHA) == FULL_RUN_ARGS
            run.delete()

    def test_a_scenario_the_catalogue_leaves_out_is_never_selected_so_a_whole_run_is_complete(self) -> None:
        run = _full_run(_SHA, {"alpha": EvalVerdict.PASS, "beta": EvalVerdict.FAIL})

        assert run.is_complete
        assert lane_args(_MONDAY, _SHA) is None

    def test_an_incomplete_full_run_is_retried_on_monday_only(self) -> None:
        _full_run(_SHA, {"alpha": EvalVerdict.PASS, "beta": EvalVerdict.SKIP})

        assert [lane_args(day, _SHA) for day in _WEEK] == [FULL_RUN_ARGS, *[SMOKE_RUN_ARGS] * 6]

    def test_a_run_on_another_commit_does_not_measure_this_one(self) -> None:
        _full_run("b" * 40, {"alpha": EvalVerdict.PASS})

        assert lane_args(_MONDAY + dt.timedelta(days=2), _SHA) == FULL_RUN_ARGS


class TestChildProcess:
    def test_a_lost_lease_kills_the_eval_process_group(self) -> None:
        task = Mock(spec=Task)
        task.renew_lease.side_effect = RuntimeError("lease lost")
        child = Mock(pid=123, returncode=None)
        child.communicate.side_effect = [TimeoutExpired("eval", 60), ("", "")]
        with (
            patch(f"{_PHASE}.spawn_session_leader", return_value=child),
            patch(f"{_PHASE}.os.killpg") as killpg,
            pytest.raises(RuntimeError, match="lease lost"),
        ):
            _run_child(task, SMOKE_RUN_ARGS, ["alpha"], {})
        killpg.assert_called_once()

    def test_the_wall_clock_deadline_kills_the_eval_and_returns_124(self) -> None:
        task = Mock(spec=Task)
        child = Mock(pid=123, returncode=None)
        child.communicate.side_effect = [TimeoutExpired("eval", 60), ("", "deadline"), ("", "")]
        with (
            patch(f"{_PHASE}._SECONDS_PER_SCENARIO", 0),
            patch(f"{_PHASE}.spawn_session_leader", return_value=child),
            patch(f"{_PHASE}.os.killpg"),
        ):
            assert _run_child(task, SMOKE_RUN_ARGS, ["alpha"], {})[0] == 124
