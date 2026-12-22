"""H24 self-heal doctor detectors — the silent-freeze classes made loud.

Each ``_check_*`` returns ``False`` (a hard FAIL that reddens ``t3 doctor``, and
so the external watchdog's ``t3 doctor --json``) when its silent-failure class is
present, and degrades to a pass when it cannot read the state — a self-heal
detector must never itself abort the doctor run.
"""

import ast
import datetime as dt
import io
import json as _json
from collections.abc import Callable
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from django.test import TestCase
from django.utils import timezone
from typer.testing import CliRunner

from teatree.cli import app as cli_app
from teatree.cli.doctor import self_heal
from teatree.cli.doctor.self_heal import check_as_json, run_self_heal_checks
from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP
from teatree.core.models import Task, TaskAttempt, Ticket
from tests.factories import TaskAttemptFactory, TaskFactory, TicketFactory

_MOD = "teatree.cli.doctor.self_heal"


def _echoes(check: Callable[[], bool]) -> tuple[bool, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        ok = check()
    return ok, buf.getvalue()


class LoopWorkerAliveCheckTest(TestCase):
    def test_free_flock_over_overdue_work_fails(self) -> None:
        overdue = [("inbox", timezone.now() - dt.timedelta(hours=1), 600)]
        with (
            mock.patch(f"{_MOD}._Probe.fleet_admits_work", return_value=True),
            mock.patch(f"{_MOD}._Probe.worker_flock_free", return_value=True),
            mock.patch(f"{_MOD}._Probe.overdue_ready_timers", return_value=overdue),
        ):
            ok, out = _echoes(self_heal._check_loop_worker_alive)
        assert ok is False
        assert "inbox" in out
        assert "worker" in out.lower()

    def test_free_flock_but_no_overdue_work_is_ok(self) -> None:
        with (
            mock.patch(f"{_MOD}._Probe.fleet_admits_work", return_value=True),
            mock.patch(f"{_MOD}._Probe.worker_flock_free", return_value=True),
            mock.patch(f"{_MOD}._Probe.overdue_ready_timers", return_value=[]),
        ):
            ok, _out = _echoes(self_heal._check_loop_worker_alive)
        assert ok is True

    def test_held_flock_is_ok(self) -> None:
        with (
            mock.patch(f"{_MOD}._Probe.fleet_admits_work", return_value=True),
            mock.patch(f"{_MOD}._Probe.worker_flock_free", return_value=False),
        ):
            ok, _out = _echoes(self_heal._check_loop_worker_alive)
        assert ok is True

    def test_a_fleet_admitting_nothing_is_ok(self) -> None:
        with mock.patch(f"{_MOD}._Probe.fleet_admits_work", return_value=False):
            ok, _out = _echoes(self_heal._check_loop_worker_alive)
        assert ok is True

    def test_a_check_that_cannot_read_is_a_failure(self) -> None:
        with mock.patch(f"{_MOD}._Probe.fleet_admits_work", side_effect=RuntimeError("boom")):
            ok, out = _echoes(self_heal._check_loop_worker_alive)
        assert ok is False
        assert "FAIL" in out


class StaleLoopTimerCollapseTest(TestCase):
    """Overdue timers collapse to one timestamp-free FAIL summary (#owner-messaging Phase 3)."""

    def test_many_overdue_timers_render_one_fail_line(self) -> None:
        overdue = [
            ("inbox", timezone.now() - dt.timedelta(hours=1), 600),
            ("ship", timezone.now() - dt.timedelta(hours=2), 600),
            ("review", timezone.now() - dt.timedelta(hours=3), 600),
        ]
        with mock.patch(f"{_MOD}._Probe.overdue_ready_timers", return_value=overdue):
            ok, out = _echoes(self_heal._check_stale_loop_timer)
        assert ok is False
        fail_lines = [ln for ln in out.splitlines() if ln.startswith("FAIL")]
        assert len(fail_lines) == 1
        # the set of names is named on the one summary line
        for name in ("inbox", "review", "ship"):
            assert name in fail_lines[0]

    def test_fail_summary_has_no_volatile_timestamp(self) -> None:
        # The watchdog RED body-hash keys on FAIL messages; an isoformat timestamp
        # there would churn the key every pass. Timestamps live on non-FAIL detail.
        run_after = timezone.now() - dt.timedelta(hours=5)
        overdue = [("inbox", run_after, 600)]
        with mock.patch(f"{_MOD}._Probe.overdue_ready_timers", return_value=overdue):
            _ok, out = _echoes(self_heal._check_stale_loop_timer)
        fail_lines = [ln for ln in out.splitlines() if ln.startswith("FAIL")]
        assert fail_lines
        assert run_after.isoformat() not in fail_lines[0]
        # the timestamp detail is still surfaced (on a non-FAIL line)
        assert run_after.isoformat() in out


class StrandedHeadlessCheckTest(TestCase):
    def test_running_headless_with_free_flock_fails(self) -> None:
        stranded = [("501", timezone.now() - dt.timedelta(hours=2))]
        with (
            mock.patch(f"{_MOD}._Probe.worker_flock_free", return_value=True),
            mock.patch(f"{_MOD}._Probe.stranded_runner_results", return_value=stranded),
        ):
            ok, out = _echoes(self_heal._check_stranded_task)
        assert ok is False
        assert "501" in out

    def test_worker_alive_is_ok(self) -> None:
        with mock.patch(f"{_MOD}._Probe.worker_flock_free", return_value=False):
            ok, _out = _echoes(self_heal._check_stranded_task)
        assert ok is True

    def test_no_stranded_rows_is_ok(self) -> None:
        with (
            mock.patch(f"{_MOD}._Probe.worker_flock_free", return_value=True),
            mock.patch(f"{_MOD}._Probe.stranded_runner_results", return_value=[]),
        ):
            ok, _out = _echoes(self_heal._check_stranded_task)
        assert ok is True


class TaskAttemptActivityCheckTest(TestCase):
    def _backdate_task(self, task: Task, *, minutes: int) -> None:
        Task.objects.filter(pk=task.pk).update(created_at=timezone.now() - dt.timedelta(minutes=minutes))

    def _backdate_attempt(self, attempt: TaskAttempt, *, minutes: int) -> None:
        TaskAttempt.objects.filter(pk=attempt.pk).update(started_at=timezone.now() - dt.timedelta(minutes=minutes))

    def _end_attempt(self, attempt: TaskAttempt, *, minutes: int) -> None:
        TaskAttempt.objects.filter(pk=attempt.pk).update(ended_at=timezone.now() - dt.timedelta(minutes=minutes))

    def test_old_active_task_without_attempts_fails(self) -> None:
        task = TaskFactory(status=Task.Status.PENDING)
        self._backdate_task(task, minutes=31)

        with mock.patch(f"{_MOD}._Probe.fleet_admits_work", return_value=True):
            ok, out = _echoes(self_heal._check_task_attempt_activity)

        assert ok is False
        assert "no task attempt" in out.lower()
        assert "31 min" in out

    def test_recent_attempt_for_active_work_passes(self) -> None:
        task = TaskFactory(status=Task.Status.CLAIMED)
        self._backdate_task(task, minutes=60)
        TaskAttemptFactory(task=task)

        with mock.patch(f"{_MOD}._Probe.fleet_admits_work", return_value=True):
            ok, out = _echoes(self_heal._check_task_attempt_activity)

        assert ok is True
        assert out == ""

    def test_a_run_holding_a_live_claim_passes_however_long_ago_its_last_attempt_ended(self) -> None:
        task = TaskFactory(status=Task.Status.CLAIMED, lease_expires_at=timezone.now() + dt.timedelta(minutes=5))
        self._backdate_task(task, minutes=60)
        attempt = TaskAttemptFactory(task=task)
        self._backdate_attempt(attempt, minutes=60)
        self._end_attempt(attempt, minutes=31)

        with mock.patch(f"{_MOD}._Probe.fleet_admits_work", return_value=True):
            ok, out = _echoes(self_heal._check_task_attempt_activity)

        assert ok is True
        assert out == ""

    def test_old_ended_attempt_with_no_successor_fails(self) -> None:
        task = TaskFactory(status=Task.Status.CLAIMED)
        self._backdate_task(task, minutes=60)
        attempt = TaskAttemptFactory(task=task)
        self._backdate_attempt(attempt, minutes=60)
        self._end_attempt(attempt, minutes=31)

        with mock.patch(f"{_MOD}._Probe.fleet_admits_work", return_value=True):
            ok, out = _echoes(self_heal._check_task_attempt_activity)

        assert ok is False
        assert "31 min" in out

    def test_recently_ended_old_attempt_passes(self) -> None:
        task = TaskFactory(status=Task.Status.CLAIMED)
        self._backdate_task(task, minutes=60)
        attempt = TaskAttemptFactory(task=task)
        self._backdate_attempt(attempt, minutes=60)
        self._end_attempt(attempt, minutes=5)

        with mock.patch(f"{_MOD}._Probe.fleet_admits_work", return_value=True):
            ok, out = _echoes(self_heal._check_task_attempt_activity)

        assert ok is True
        assert out == ""

    def test_no_active_work_passes(self) -> None:
        task = TaskFactory(status=Task.Status.COMPLETED)
        attempt = TaskAttemptFactory(task=task)
        self._backdate_attempt(attempt, minutes=60)

        with mock.patch(f"{_MOD}._Probe.fleet_admits_work", return_value=True):
            ok, out = _echoes(self_heal._check_task_attempt_activity)

        assert ok is True
        assert out == ""

    def test_disabled_runner_passes(self) -> None:
        task = TaskFactory(status=Task.Status.PENDING)
        self._backdate_task(task, minutes=60)

        with mock.patch(f"{_MOD}._Probe.fleet_admits_work", return_value=False):
            ok, out = _echoes(self_heal._check_task_attempt_activity)

        assert ok is True
        assert out == ""


class StaleLoopTimerCheckTest(TestCase):
    def test_overdue_timer_fails(self) -> None:
        due = timezone.now() - dt.timedelta(minutes=30)
        with mock.patch(f"{_MOD}._Probe.overdue_ready_timers", return_value=[("review", due, 600)]):
            ok, out = _echoes(self_heal._check_stale_loop_timer)
        assert ok is False
        assert "review" in out

    def test_no_overdue_timer_is_ok(self) -> None:
        with mock.patch(f"{_MOD}._Probe.overdue_ready_timers", return_value=[]):
            ok, _out = _echoes(self_heal._check_stale_loop_timer)
        assert ok is True


class FailedTaskOnLiveTicketCheckTest(TestCase):
    def test_parked_failed_task_warns_without_failing(self) -> None:
        ticket = TicketFactory(state=Ticket.State.CODED)
        TaskFactory(ticket=ticket, status="failed", execution_reason=HALT_STAMP)
        ok, out = _echoes(self_heal._check_failed_tasks_on_live_tickets)
        assert ok is True
        assert "WARN" in out

    def test_failed_task_on_live_ticket_fails(self) -> None:
        ticket = TicketFactory(state=Ticket.State.CODED)
        TaskFactory(ticket=ticket, status="failed")
        ok, out = _echoes(self_heal._check_failed_tasks_on_live_tickets)
        assert ok is False
        assert f"#{ticket.ticket_number}" in out

    def test_failed_task_on_terminal_ticket_is_ok(self) -> None:
        ticket = TicketFactory(state=Ticket.State.MERGED)
        TaskFactory(ticket=ticket, status="failed")
        ok, _out = _echoes(self_heal._check_failed_tasks_on_live_tickets)
        assert ok is True

    def test_no_failed_tasks_is_ok(self) -> None:
        ticket = TicketFactory(state=Ticket.State.CODED)
        TaskFactory(ticket=ticket, status="pending")
        ok, _out = _echoes(self_heal._check_failed_tasks_on_live_tickets)
        assert ok is True

    def test_failed_task_on_cadence_anchor_is_ok(self) -> None:
        # A `<scheme>://<overlay>` loop-cadence anchor is a
        # recurring schedule, not deliverable work — it can never reach a terminal
        # state, so any cadence tick that ever failed pins the FAIL forever.
        ticket = TicketFactory(state=Ticket.State.NOT_STARTED, issue_url="scanning-news://t3-teatree")
        TaskFactory(ticket=ticket, status="failed")
        ok, _out = _echoes(self_heal._check_failed_tasks_on_live_tickets)
        assert ok is True

    def test_failed_task_with_a_successor_is_ok(self) -> None:
        # A ticket that was re-dispatched after the failure is being
        # advanced, so naming it forever is what grew the line to 44 unactionable tickets.
        ticket = TicketFactory(state=Ticket.State.CODED)
        TaskFactory(ticket=ticket, status="failed")
        TaskFactory(ticket=ticket, status="pending")
        ok, _out = _echoes(self_heal._check_failed_tasks_on_live_tickets)
        assert ok is True

    def test_failure_after_a_successful_task_is_still_reported(self) -> None:
        # The inverse ordering: the newest task IS the failure, so nothing succeeded it.
        ticket = TicketFactory(state=Ticket.State.CODED)
        TaskFactory(ticket=ticket, status="completed")
        TaskFactory(ticket=ticket, status="failed")
        ok, out = _echoes(self_heal._check_failed_tasks_on_live_tickets)
        assert ok is False
        assert f"#{ticket.ticket_number}" in out

    def test_failed_task_on_bare_number_row_is_ok(self) -> None:
        # A bare-number `issue_url` is malformed debris from
        # a write path that no longer exists. `derive_issue_number` still renders it as a
        # forge-looking `#3274`, which is what made it read as frozen issue work.
        ticket = TicketFactory(state=Ticket.State.WORK_STARTED, issue_url="3274", overlay="")
        TaskFactory(ticket=ticket, status="failed")
        ok, _out = _echoes(self_heal._check_failed_tasks_on_live_tickets)
        assert ok is True


class RunAllAndJsonTest(TestCase):
    def test_run_self_heal_checks_false_when_one_fails(self) -> None:
        with mock.patch(f"{_MOD}._check_stale_loop_timer", return_value=False), redirect_stdout(io.StringIO()):
            assert run_self_heal_checks() is False

    def test_run_self_heal_checks_true_when_all_pass(self) -> None:
        names = (
            "_check_loop_worker_alive",
            "_check_stranded_task",
            "_check_stale_loop_timer",
            "_check_failed_tasks_on_live_tickets",
        )
        with mock.patch.multiple(_MOD, **dict.fromkeys(names, mock.DEFAULT)) as mocks:
            for m in mocks.values():
                m.return_value = True
            assert run_self_heal_checks() is True

    def test_check_as_json_emits_ok_and_findings(self) -> None:
        def fake_check() -> bool:
            print("FAIL  the worker is down")  # noqa: T201 — the doctor echo the JSON surface parses
            print("OK    everything else")  # noqa: T201 — the doctor echo the JSON surface parses
            return False

        buf = io.StringIO()
        with redirect_stdout(buf):
            ok = check_as_json(fake_check)
        payload = _json.loads(buf.getvalue())
        assert ok is False
        assert payload["ok"] is False
        levels = {f["level"] for f in payload["findings"]}
        assert "FAIL" in levels
        assert any(f["message"] == "the worker is down" for f in payload["findings"])

    def test_a_crashing_check_still_emits_a_verdict_naming_the_cause(self) -> None:
        # The doctor plane went dark for 72 watchdog passes because `packaging` was an
        # undeclared runtime dep: the eager import raised, `run_checks()` never returned,
        # and the JSON line — emitted only AFTER it returns — was never written at all.
        # Zero bytes is the one verdict the watchdog cannot name a cause for, so a crash
        # must degrade to a RED verdict that carries its own exception text.
        boom = ModuleNotFoundError("No module named 'packaging'")

        def crashing_check() -> bool:
            print("OK    the checks that ran before the crash")  # noqa: T201 — the doctor echo the JSON surface parses
            raise boom

        buf = io.StringIO()
        with redirect_stdout(buf):
            ok = check_as_json(crashing_check)

        payload = _json.loads(buf.getvalue())
        assert ok is False
        assert payload["ok"] is False
        crash = [f for f in payload["findings"] if f["level"] == "FAIL" and "packaging" in f["message"]]
        assert crash, payload["findings"]
        assert "ModuleNotFoundError" in crash[0]["message"]
        # The echoes the run DID produce before dying survive alongside the crash line.
        assert any(f["message"] == "the checks that ran before the crash" for f in payload["findings"])


class DoctorJsonSurfaceTest(TestCase):
    """`--json` routes to the JSON surface; a subcommand-only call never does."""

    def test_json_flag_routes_to_check_as_json(self) -> None:
        def _emit(_run) -> bool:
            print('{"ok": true, "findings": []}')  # noqa: T201 — the JSON surface under test
            return True

        with mock.patch(f"{_MOD}.check_as_json", side_effect=_emit) as spy:
            result = CliRunner().invoke(cli_app, ["doctor", "check", "--json"])
        assert spy.called
        assert '"ok": true' in result.output

    def test_json_without_repair_threads_repair_false(self) -> None:
        """`--json` alone must not run the checks with repair implicitly enabled.

        The watchdog's unattended `t3 doctor check --json` re-pointed the global
        editable install because the JSON path re-invoked the checks with the
        `--repair` OptionInfo sentinel (truthy). The JSON callable now threads the
        resolved `repair=False`.
        """
        import teatree.cli.doctor.app as doctor_app_mod

        captured: dict[str, bool] = {}

        def _run_checks(*, repair: bool = False, slack_roundtrip: bool = False) -> bool:
            captured["repair"] = repair
            captured["slack_roundtrip"] = slack_roundtrip
            return True

        with mock.patch.object(doctor_app_mod, "run_doctor_checks", side_effect=_run_checks):
            result = CliRunner().invoke(cli_app, ["doctor", "check", "--json"])
        assert captured["repair"] is False
        assert captured["slack_roundtrip"] is False
        assert result.exit_code == 0

    def test_json_with_repair_threads_repair_true(self) -> None:
        """`--json --repair` threads the resolved `repair=True` through the JSON path."""
        import teatree.cli.doctor.app as doctor_app_mod

        captured: dict[str, bool] = {}

        def _run_checks(*, repair: bool = False, slack_roundtrip: bool = False) -> bool:
            captured["repair"] = repair
            captured["slack_roundtrip"] = slack_roundtrip
            return True

        with mock.patch.object(doctor_app_mod, "run_doctor_checks", side_effect=_run_checks):
            CliRunner().invoke(cli_app, ["doctor", "check", "--json", "--repair"])
        assert captured["repair"] is True
        assert captured["slack_roundtrip"] is False

    def test_json_with_slack_roundtrip_threads_true(self) -> None:
        """`--json --slack-roundtrip` threads `slack_roundtrip=True` without disturbing `repair`."""
        import teatree.cli.doctor.app as doctor_app_mod

        captured: dict[str, bool] = {}

        def _run_checks(*, repair: bool = False, slack_roundtrip: bool = False) -> bool:
            captured["repair"] = repair
            captured["slack_roundtrip"] = slack_roundtrip
            return True

        with mock.patch.object(doctor_app_mod, "run_doctor_checks", side_effect=_run_checks):
            CliRunner().invoke(cli_app, ["doctor", "check", "--json", "--slack-roundtrip"])
        assert captured["slack_roundtrip"] is True
        assert captured["repair"] is False

    def test_check_without_json_does_not_route_to_json(self) -> None:
        """The bare subcommand takes the non-JSON branch, so ``check_as_json`` stays untouched.

         ``run_doctor_checks`` is stubbed for the same reason every ``--json`` sibling above
         stubs it: the assertion is about which branch ``check`` picks, and the real aggregate
         answers a different question at the price of every check it owns — token-permission
         probes, the Slack round-trip and a ``claude mcp list`` subprocess among them. Stubbing
         the nested ``run_self_heal_checks`` alone left the rest of that aggregate live on the
         one test in this class that does not pass ``--json``, which is how a pure routing
         assertion came to exceed the global 60s ``pytest-timeout`` under shard contention
        .
        """
        import teatree.cli.doctor.app as doctor_app_mod

        with (
            mock.patch(f"{_MOD}.check_as_json") as spy,
            mock.patch.object(doctor_app_mod, "run_doctor_checks", return_value=True),
        ):
            CliRunner().invoke(cli_app, ["doctor", "check"])
        assert not spy.called


class ParseFindingsTest(TestCase):
    def test_levels_and_messages_split(self) -> None:
        text = "FAIL  boom\nWARN  careful\nOK    fine\nAll checks passed\n"
        findings = self_heal._Probe.parse_findings(text)
        assert [(f["level"], f["message"]) for f in findings] == [
            ("FAIL", "boom"),
            ("WARN", "careful"),
            ("OK", "fine"),
            ("INFO", "All checks passed"),
        ]

    def test_blank_lines_skipped(self) -> None:
        assert self_heal._Probe.parse_findings("\n\n  \n") == []

    def test_each_finding_carries_its_volatility_normalized_identity(self) -> None:
        """The watchdog keys its owner DM on identities, so the doctor must emit them."""
        before = self_heal._Probe.parse_findings("FAIL  clone is 17 commit(s) behind origin/main\n")
        after = self_heal._Probe.parse_findings("FAIL  clone is 18 commit(s) behind origin/main\n")
        assert before[0]["identity"] == after[0]["identity"]
        assert before[0]["message"] != after[0]["message"]


def _detector_docstring_bullets() -> list[str]:
    """The module docstring's detector list, each bullet folded onto one line."""
    bullets: list[str] = []
    for line in (self_heal.__doc__ or "").splitlines():
        if line.startswith("- "):
            bullets.append(line)
        elif bullets and line.startswith("    "):
            bullets[-1] += " " + line.strip()
    return bullets


def _wired_check_expressions() -> list[str]:
    """The checks ``run_self_heal_checks`` actually runs, read off its own source."""
    source = Path(str(self_heal.__file__)).read_text(encoding="utf-8")
    wired = [
        [ast.unparse(element) for element in node.value.elts]
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == "checks"
    ]

    assert wired, "run_self_heal_checks no longer declares its `checks` tuple"
    return wired[0]


class DetectorRepairAnnotationTest(TestCase):
    """The asymmetry between repairing and reporting detectors must be readable, not grepped."""

    def test_every_detector_says_whether_it_repairs_or_only_reports(self) -> None:
        unannotated = [
            bullet for bullet in _detector_docstring_bullets() if "REPAIRS" not in bullet and "REPORTS" not in bullet
        ]

        assert not unannotated, f"annotate these detectors REPAIRS/REPORTS: {unannotated}"

    def test_the_annotated_list_covers_every_wired_detector(self) -> None:
        # A detector added to the sequence but not to the list would leave the asymmetry
        # invisible again — which is the whole defect the annotation exists to end.
        assert len(_detector_docstring_bullets()) == len(_wired_check_expressions())
