"""The checks a slot can never pass: the worker answers each from its own database, credentials and probe rows."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from teatree.box_probe.box_probe_rows import Row, State
from teatree.core.models import ConfigSetting, Ticket
from teatree.smoke.connector_probes import WORKER_CHECKS
from teatree.smoke.smoke_rubric import BLOCKED, FAILED, NOT_TESTABLE, WORKED
from teatree.smoke.worker_host_probes import CONTROL_DB_KEY, WorkerHostProbes, from_rows
from teatree.smoke.worker_probes import RunContext

pytestmark = pytest.mark.django_db

_CONTEXT = RunContext(Ticket(pk=5), {})
_NOW = timezone.now()


def _loop(name: str, *, override: bool | None = None, due_in: float = 60) -> SimpleNamespace:
    return SimpleNamespace(name=name, enabled=override, admitted=True, overdue=lambda now: due_in <= 0)


def _report(*loops: SimpleNamespace, stalled: bool = False) -> SimpleNamespace:
    return SimpleNamespace(mini_loops=loops, stalled=stalled, generated_at=_NOW)


class TestFromRows:
    def test_all_ok_works_and_the_evidence_names_rows_and_states_only(self) -> None:
        answer = from_rows([Row("agent-isolation", State.OK, "invented detail"), Row("agent-grant", State.OK, "x")])

        assert (answer.result, answer.evidence) == (WORKED, "agent-isolation ok, agent-grant ok")

    def test_a_warn_is_blocked_and_never_reads_green_and_a_red_fails(self) -> None:
        warned = from_rows([Row("agent-isolation", State.WARN, "invented detail"), Row("agent-grant", State.OK, "")])
        red = from_rows([Row("model", State.RED, "invented detail"), Row("agent-grant", State.WARN, "")])

        assert warned.result == BLOCKED
        assert red.result == FAILED
        assert "invented detail" not in red.evidence
        assert "t3 teatree box probe" in red.fix


class TestLoops:
    def test_the_preset_the_overrides_and_the_overdue_loops_are_counted(self) -> None:
        probes = WorkerHostProbes(
            loop_report=lambda: _report(_loop("ship", override=True), _loop("intake", due_in=-5), _loop("dream")),
            active_preset=lambda: SimpleNamespace(name="day"),
        )

        answer = probes.loops(_CONTEXT)

        assert (answer.result, answer.evidence) == (WORKED, "preset day, 1 overrides, 1 of 3 loops overdue")

    def test_a_stalled_tick_fails_and_no_preset_is_said(self) -> None:
        probes = WorkerHostProbes(loop_report=lambda: _report(_loop("ship"), stalled=True), active_preset=lambda: None)

        answer = probes.loops(_CONTEXT)

        assert (answer.result, answer.evidence) == (
            FAILED,
            "tick stalled: preset none, 0 overrides, 0 of 1 loops overdue",
        )


class TestModelRoutes:
    def test_each_configured_route_row_is_read_without_another_model_route(self) -> None:
        probes = WorkerHostProbes(model_route_rows=lambda: [Row("model", State.OK, "")])

        answer = probes.model_routes(_CONTEXT)

        assert answer.result == WORKED
        assert answer.evidence == "model ok"

    def test_no_configured_lane_is_not_testable_yet_never_failed(self) -> None:
        probes = WorkerHostProbes(model_route_rows=list)

        answer = probes.model_routes(_CONTEXT)

        assert (answer.result, answer.evidence) == (
            NOT_TESTABLE,
            "no credential lane configured",
        )

    def test_a_red_configured_lane_fails(self) -> None:
        rows = [Row("model", State.OK, ""), Row("model", State.RED, "")]
        probes = WorkerHostProbes(model_route_rows=lambda: rows)

        answer = probes.model_routes(_CONTEXT)

        assert answer.result == FAILED
        assert answer.evidence == "model ok, model red"

    def test_every_route_answering_works(self) -> None:
        rows = [Row("model", State.OK, ""), Row("model", State.OK, "")]
        probes = WorkerHostProbes(model_route_rows=lambda: rows)

        assert probes.model_routes(_CONTEXT) == from_rows(rows)


class TestDefaultRowSources:
    def test_the_default_slot_probe_reads_its_own_module(self) -> None:
        slot = Row("agent-isolation", State.WARN, "")
        with patch("teatree.agent_sandbox.probe.agent_sandbox_rows", return_value=[slot]):
            assert WorkerHostProbes().slot_ready(_CONTEXT) == from_rows([slot])


class TestPages:
    def test_the_admin_index_renders_for_a_signed_in_admin_and_its_sign_in_page_answers_unsigned(self) -> None:
        answer = WORKER_CHECKS["admin-pages"](_CONTEXT)

        assert (answer.result, answer.evidence) == (WORKED, "2 pages asked: 200, 200")

    def test_the_dashboard_pages_answer_without_an_error(self) -> None:
        with patch("teatree.smoke.smoke_status.open_runs", return_value=[]):
            answer = WORKER_CHECKS["dashboard"](_CONTEXT)

        assert answer.result == WORKED, answer
        assert "pages asked" in answer.evidence

    def test_a_missing_page_fails(self) -> None:
        answer = WorkerHostProbes().pages(signed_in=("/no-such-page-for-the-smoke/",))

        assert answer.result == FAILED
        assert answer.evidence == "1 pages asked: 404"


class TestControlDb:
    def test_the_setting_is_written_and_read_back_and_nothing_stays_written(self) -> None:
        before = list(ConfigSetting.objects.values_list("scope", "key", "value"))

        answer = WORKER_CHECKS["control-db"](_CONTEXT)

        assert answer.result == WORKED, answer
        assert answer.evidence.startswith(f"{CONTROL_DB_KEY} written and read back, then rolled back; PostgreSQL ")
        assert list(ConfigSetting.objects.values_list("scope", "key", "value")) == before


class TestWorkerHostProbes:
    def test_the_moved_checks_have_their_probe_in_the_one_table(self) -> None:
        moved = {"dashboard", "admin-pages", "control-db", "loops", "model-routes", "slot-ready"}

        assert moved <= set(WORKER_CHECKS)
