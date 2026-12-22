from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from teatree.core.factory.operational_health import collect_signals
from teatree.core.modelkit.task_failure_taxonomy import CANCELLED_PREFIX, FailureKind
from teatree.core.models import AgentRouteAvailability, Session, Task, TaskAttempt, Ticket
from teatree.core.models.agent_route_availability import UNAVAILABLE_TTL

_RESULT_ERROR = "result_error: subtype=error_during_execution — the stream ended"
_KILLED = "Traceback (most recent call last):\nProcessError: Command killed by SIGTERM (exit code: -15)"


def _route_signals() -> dict[str, str]:
    return {signal.fingerprint: signal.summary for signal in collect_signals().signals if signal.kind == "agent_route"}


def _hold(model: str, *, phase: str, lasting: timedelta, observed_ago: timedelta = timedelta()) -> None:
    observed = timezone.now() - observed_ago
    AgentRouteAvailability.objects.create(
        harness="claude_sdk",
        provider="subscription_oauth",
        model=model,
        phase=phase,
        unavailable_reason=f"{model} refused",
        observed_at=observed,
        retry_at=observed + lasting,
    )


class TestAHeldRouteIsAHealthRow(TestCase):
    def test_only_a_live_hold_longer_than_a_probe_answer_is_listed(self) -> None:
        _hold("claude-opus-5-5", phase="coding", lasting=timedelta(hours=1))
        _hold("claude-sonnet-5-5", phase="coding", lasting=UNAVAILABLE_TTL)
        _hold("claude-haiku-5-5", phase="reviewing", lasting=timedelta(hours=1), observed_ago=timedelta(hours=2))

        held = _route_signals()["agent-routes-held"]

        assert held.startswith("dispatch skips these routes for now: claude_sdk/claude-opus-5-5 (subscription_oauth)")
        assert "for coding until " in held
        assert held.endswith("claude-opus-5-5 refused")
        assert "sonnet" not in held
        assert "haiku" not in held

    def test_a_held_reason_is_shown_scrubbed_on_one_bounded_line(self) -> None:
        token = "glpat-" + "Kq3" * 8  # privacy-scan:allow synthetic token
        observed = timezone.now()
        AgentRouteAvailability.objects.create(
            harness="claude_sdk",
            model="claude-opus-5-5",
            phase="coding",
            unavailable_reason=f"refused at https://bot:{token}@forge.example/x\nwith {token}" + " tail" * 80,
            observed_at=observed,
            retry_at=observed + timedelta(hours=1),
        )

        held = _route_signals()["agent-routes-held"]

        assert token not in held
        assert "bot:" not in held
        assert "<redacted>" in held
        assert "\n" not in held
        assert len(held.rsplit(" UTC: ", 1)[1]) <= 160

    def test_no_hold_raises_no_row(self) -> None:
        assert "agent-routes-held" not in _route_signals()


class TestARouteFailingAPhaseAgainIsAHealthRow(TestCase):
    def setUp(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://github.com/souliane/teatree/issues/9301", overlay="teatree")
        self.session = Session.objects.create(ticket=ticket, overlay="teatree")

    def _failed(self, model: str, *, phase: str, error: str = _RESULT_ERROR, ago: timedelta = timedelta()) -> None:
        task = Task.objects.create(
            ticket=self.session.ticket, session=self.session, phase=phase, status=Task.Status.FAILED
        )
        TaskAttempt.objects.create(
            task=task,
            ended_at=timezone.now() - ago,
            exit_code=1,
            error=error,
            selected_harness="claude_sdk",
            selected_model=model,
        )

    def test_the_row_counts_failures_per_route_phase_and_cause(self) -> None:
        self._failed("claude-opus-5-5", phase="coding")
        self._failed("claude-opus-5-5", phase="coding")
        self._failed("claude-opus-5-5", phase="reviewing")
        self._failed("claude-sonnet-5-5", phase="coding", ago=timedelta(hours=25))
        self._failed("claude-sonnet-5-5", phase="coding")
        self._failed("claude-sonnet-5-5", phase="coding", error=f"{CANCELLED_PREFIX}by an operator")
        self._failed("claude-haiku-5-5", phase="coding", error=_KILLED)
        self._failed("claude-haiku-5-5", phase="coding", error=_KILLED)

        failing = _route_signals()["agent-route-failures"]

        assert failing == (
            "routes failing again in the last 24h: claude_sdk/claude-opus-5-5 failed coding 2 times: "
            f"{FailureKind.RESULT_ERROR.label}"
        )

    def test_a_single_failure_raises_no_row(self) -> None:
        self._failed("claude-opus-5-5", phase="coding")

        assert "agent-route-failures" not in _route_signals()
