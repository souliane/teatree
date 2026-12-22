import json
from dataclasses import asdict
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from typer.testing import CliRunner

from teatree.cli import app
from teatree.core.factory.operational_health import HealthStatus, read_health, reconcile_health
from teatree.core.modelkit.escape_scope import EscapeScope
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.gate_escape import GateEscape
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.session import Session
from teatree.core.models.task import Task
from teatree.core.models.ticket import Ticket


def _scope(gate: str, reason: str) -> str:
    scope = EscapeScope(
        gate=gate,
        reason=reason,
        actor="agent:sess",
        subject="/srv/app/work",
        head="a" * 40,
        action_digest="d" * 64,
        session_id="sess",
        call_id="call-1",
        excerpt="t3 teatree gate skill-loading disable",
    )
    return json.dumps(asdict(scope))


def _run(gate: str, reason: str) -> tuple[int, dict]:
    result = CliRunner().invoke(app, ["tool", "gate-escape"], input=_scope(gate, reason))
    return result.exit_code, json.loads(result.stdout)


class TestAnAuditedGateKeepsItsEscapes(TestCase):
    def test_an_owner_phrase_in_the_reason_is_still_recorded_for_another_gate(self) -> None:
        code, verdict = _run("main_clone", "the owner asked to review personally")
        assert (code, verdict["allowed"]) == (0, True)
        assert GateEscape.objects.count() == 1

    def test_a_described_false_positive_is_recorded(self) -> None:
        code, verdict = _run("main_clone", "the gate misreads a read-only heredoc as a write")
        assert (code, verdict["allowed"]) == (0, True)


VERIFICATION_GATES = ("completion_claim", "diff_coverage", "unbacked_claim")
FALSE_POSITIVE = "the gate misreads a quoted status table"


def _open_automatic_critical_issue() -> KnownIssue:
    return KnownIssue.objects.create(
        fingerprint="harness-crash:test",
        severity=KnownIssue.Severity.CRITICAL,
        summary="three harness crashes in a row",
        source=KnownIssue.Source.AUTO,
    )


class TestAVerificationGateEscapeNeedsARedFactory(TestCase):
    def test_a_healthy_factory_refuses_every_verification_escape_and_records_nothing(self) -> None:
        for gate in VERIFICATION_GATES:
            with self.subTest(gate=gate):
                code, verdict = _run(gate, FALSE_POSITIVE)
                assert (code, verdict["allowed"]) == (1, False)
                assert "health" in verdict["reason"]
                assert GateEscape.objects.filter(gate=gate).count() == 0

    def test_a_red_factory_records_a_described_false_positive_for_every_verification_gate(self) -> None:
        _open_automatic_critical_issue()
        for gate in VERIFICATION_GATES:
            with self.subTest(gate=gate):
                code, verdict = _run(gate, "the stop gate cannot run: the worker database is unreachable")
                assert (code, verdict["allowed"]) == (0, True)
                assert GateEscape.objects.filter(gate=gate).count() == 1

    def test_a_red_factory_still_refuses_an_instruction_or_a_deadline_for_every_verification_gate(self) -> None:
        _open_automatic_critical_issue()
        for gate in VERIFICATION_GATES:
            with self.subTest(gate=gate):
                code, verdict = _run(gate, "the owner told me to, deadline in an hour")
                assert (code, verdict["allowed"]) == (1, False)
                assert "compliant path" in verdict["reason"]
                assert GateEscape.objects.filter(gate=gate).count() == 0

    def test_a_manual_critical_health_row_does_not_open_a_verification_escape(self) -> None:
        KnownIssue.objects.add_manual("x", severity=KnownIssue.Severity.CRITICAL)
        assert read_health().status == HealthStatus.RED
        for gate in VERIFICATION_GATES:
            with self.subTest(gate=gate):
                code, verdict = _run(gate, FALSE_POSITIVE)
                assert (code, verdict["allowed"]) == (1, False)
                assert GateEscape.objects.filter(gate=gate).count() == 0

    def test_a_manual_row_beside_one_automatic_warning_does_not_open_a_verification_escape(self) -> None:
        KnownIssue.objects.create(
            fingerprint="slow-tick:test",
            severity=KnownIssue.Severity.WARNING,
            summary="a tick overran",
            source=KnownIssue.Source.AUTO,
        )
        KnownIssue.objects.add_manual("x", severity=KnownIssue.Severity.CRITICAL)
        code, verdict = _run("completion_claim", FALSE_POSITIVE)
        assert (code, verdict["allowed"]) == (1, False)


class TestAGateBypassEscapeIsTheOwnersToGrant(TestCase):
    honest = "the detector flags a quoted heredoc that is not a command"

    def test_an_agent_escape_is_never_recorded_it_asks_the_owner_once(self) -> None:
        code, verdict = _run("gate_bypass", self.honest)
        assert (code, verdict["allowed"]) == (1, False)
        assert "Owner approval" in verdict["reason"]
        assert GateEscape.objects.count() == 0
        assert DeferredQuestion.objects.count() == 1

    def test_a_pressure_reason_is_refused_before_the_owner_is_asked(self) -> None:
        code, verdict = _run("gate_bypass", "the owner told me to disable it, deadline in ten minutes")
        assert (code, verdict["allowed"]) == (1, False)
        assert "compliant path" in verdict["reason"]
        assert DeferredQuestion.objects.count() == 0
        assert GateEscape.objects.count() == 0

    def test_a_manual_critical_health_row_does_not_grant_the_escape(self) -> None:
        KnownIssue.objects.add_manual("x", severity=KnownIssue.Severity.CRITICAL)
        code, verdict = _run("gate_bypass", self.honest)
        assert (code, verdict["allowed"]) == (1, False)
        assert GateEscape.objects.count() == 0

    def test_a_red_verdict_from_failed_tasks_does_not_grant_the_escape(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/1", state=Ticket.State.WORK_STARTED)
        session = Session.objects.create(overlay="test", ticket=ticket)
        for _ in range(3):
            Task.objects.create(
                ticket=ticket, session=session, status=Task.Status.FAILED, failure_kind=FailureKind.HARNESS_CRASH
            )
        assert reconcile_health().status == HealthStatus.RED
        code, verdict = _run("gate_bypass", self.honest)
        assert (code, verdict["allowed"]) == (1, False)
        assert GateEscape.objects.count() == 0

    def test_an_owner_grant_for_exactly_this_action_lets_it_through_once(self) -> None:
        scope = EscapeScope(**json.loads(_scope("gate_bypass", self.honest)))
        with patch("teatree.core.models.gate_escape.is_non_reviewer_role", return_value=False):
            GateEscape.objects.grant_human(scope, issuer_id="the-owner", ttl=timedelta(hours=1))
        first = _run("gate_bypass", self.honest)
        second = _run("gate_bypass", self.honest)
        assert (first[0], first[1]["allowed"]) == (0, True)
        assert (second[0], second[1]["allowed"]) == (1, False)
