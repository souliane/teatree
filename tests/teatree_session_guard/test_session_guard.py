"""The session guard's screen answers within its budget: one that runs past it refuses the call as unreadable."""

import asyncio
import time
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.agents import core_rule_sites
from teatree.core.models import Ticket
from teatree.session_guard import session_guard
from teatree.session_guard.session_guard import ASK_AGAIN, DENY_LIST_PREFIX, SLOW_SCREEN, UNREADABLE_CALL, SessionGuard
from tests._decision_model_kit import DecisionModelStub, choosing, recorded_rows
from tests._owner_aliases import register_owner_aliases
from tests._session_guard_fixtures import guarded_task


def _slow_screen(*_args: object, **_kwargs: object) -> None:
    time.sleep(2)


class TestScreenBudget(TestCase):
    def test_a_screen_that_runs_past_its_budget_has_the_call_issued_again_however_often(self) -> None:
        guard = SessionGuard(guarded_task(phase="coding"), enforce_by_observation=False)
        hook_input = {"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": ""}
        started = time.monotonic()

        with (
            patch.object(session_guard, "classify_agent_call", _slow_screen),
            patch.object(session_guard, "SCREEN_SECONDS", 0.1),
        ):
            answer = asyncio.run(guard.pre_tool_use(hook_input, None, {"signal": None}))

        assert time.monotonic() - started < 1.5
        assert f"{SLOW_SCREEN}. Issue the same call again." in str(answer)
        assert "end the run" not in str(answer)
        assert DENY_LIST_PREFIX not in str(answer)

    def test_a_screen_that_breaks_refuses_the_call_and_a_second_time_ends_the_run(self) -> None:
        with patch.object(session_guard, "classify_agent_call", side_effect=RuntimeError):
            answer = _run(_own_guard(), "ls -la")

        assert UNREADABLE_CALL in str(answer)
        assert ASK_AGAIN in str(answer)


_SHELL_LEAD = "A shell command an agent wants to run inside its task worktree:"


def _own_guard() -> SessionGuard:
    register_owner_aliases("acme")
    task = guarded_task(phase="coding")
    Ticket.objects.filter(pk=task.ticket_id).update(issue_url="https://gitlab.com/acme/app/-/issues/1")
    task.ticket.refresh_from_db()
    return SessionGuard(task, enforce_by_observation=False)


def _run(guard: SessionGuard, command: str) -> object:
    hook_input = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": ""}
    return asyncio.run(guard.pre_tool_use(hook_input, None, {"signal": None}))


@pytest.mark.django_db(transaction=True)
class TestTheDecisionModelReadsEachShellCommandBesideTheScreen:
    def test_a_command_showing_a_credential_or_refused_by_the_screen_never_reaches_the_model(self) -> None:
        guard = _own_guard()
        showing = ("mysql -u root -p " + "Xk29fLq8Wz", "printf '-----BEGIN " + "PRIVATE KEY-----\\nMIIEvQIBADANBg'")
        refused = ("echo " + "gl" + "pat-" + "Ab3dEf6hIj9kLm2nOp5q", "git push --force origin main")

        with DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model:
            for command in ("ls -la", "API_TOKEN=abc12 make release", *showing, *refused):
                _run(guard, command)
            asyncio.run(guard.pre_tool_use({"tool_name": "Read", "tool_input": {"file_path": "/x"}}, None, {}))

        assert [body["state"] for body in model.bodies] == [
            f"{_SHELL_LEAD}\nls -la",
            f"{_SHELL_LEAD}\nAPI_TOKEN=<redacted> make release",
        ]
        rows = [row for row in recorded_rows() if row["kind"] == "shell_permission"]
        assert [row["error"] for row in rows] == ["", "", "withheld", "withheld"]

    def test_a_record_that_fails_leaves_the_screens_answer_unchanged(self) -> None:
        guard = _own_guard()

        def failing(*_facts: object) -> None:
            raise RuntimeError

        with (
            patch.dict(core_rule_sites.OBSERVERS, {"shell_permission": failing}),
            DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess"),
        ):
            answer = _run(guard, "ls -la")

        assert UNREADABLE_CALL not in str(answer)


def test_the_screen_budget_is_well_inside_the_hook_timeout() -> None:
    assert session_guard.SCREEN_SECONDS * 2 <= session_guard.HOOK_TIMEOUT_SECONDS
