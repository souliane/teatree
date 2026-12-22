import asyncio
import json
import os
import stat
import sys
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from claude_agent_sdk import ClaudeAgentOptions, SystemMessage

import teatree.agents.runner as runner_mod
from teatree.agents.claude_sdk_session import ClaudeSdkSession
from teatree.agents.harness import ClaudeSdkHarness, HarnessSession
from teatree.agents.live_control import RejectCode, SteerRejectedError
from teatree.agents.live_idle import IdlePolicy
from teatree.agents.runner import run_agent
from teatree.core.models import IssuedSession, PlanArtifact, Session, Task, TaskAttempt, Ticket
from teatree.core.models.types import AdequacySection, PlanAdequacy

type Step = dict[str, object]

_REFUSED_RESUME = (
    "result_error: context_exhausted — subtype=success — the resumed conversation ended without taking a turn"
)
_DECLINED = "the CLI declined the resumed turn"
_PARKED_SESSION = "34587c14-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
_ENVELOPE = {"summary": "continued the parked work", "files_modified": [{"path": "src/x.py", "action": "modified"}]}
_ADEQUACY = PlanAdequacy(
    design=AdequacySection(content="resume the parked conversation"),
    integration_seams=AdequacySection(none_reason="the attempt is driven through its public entry point"),
    edge_cases=AdequacySection(none_reason="the stream shapes are the scenarios"),
    test_strategy=AdequacySection(content="this test"),
    acceptance_criteria=AdequacySection(none_reason="the ticket states the acceptance in prose"),
)

# No test here sends a follow-up turn, so the production 60 s idle window only adds a wait to each finished run.
_SHORT_IDLE_WINDOW_SECONDS = 0.2
_LONGEST_RUN_WITHOUT_THE_PRODUCTION_WINDOW_SECONDS = 30

_CLI_SOURCE = """
import json
import os
import sys
import time

STEPS = json.loads(__STEPS__)


def emit(message):
    sys.stdout.write(json.dumps(message) + "\\n")
    sys.stdout.flush()


for raw in sys.stdin:
    message = json.loads(raw)
    if message["type"] == "control_request":
        reply = {"subtype": "success", "request_id": message["request_id"], "response": {}}
        emit({"type": "control_response", "response": reply})
    elif message["type"] == "user":
        for step in STEPS:
            if "emit" in step:
                emit(step["emit"])
            elif "sleep" in step:
                time.sleep(step["sleep"])
            elif "exit" in step:
                sys.exit(0)
            else:
                while not os.path.exists(step["await_file"]):
                    time.sleep(0.02)
"""


def _emit(message: dict[str, object]) -> Step:
    return {"emit": message}


def _assistant(block: dict[str, object]) -> Step:
    return _emit(
        {"type": "assistant", "session_id": "s", "message": {"role": "assistant", "model": "m", "content": [block]}}
    )


def _text(text: str) -> Step:
    return _assistant({"type": "text", "text": text})


_RAN_A_COMMAND = _assistant({"type": "tool_use", "id": "bash-1", "name": "Bash", "input": {"command": "git status"}})


def _result(num_turns: int, *, text: str = "", is_error: bool = False) -> Step:
    return _emit(
        {
            "type": "result",
            "subtype": "success",
            "duration_ms": 1,
            "duration_api_ms": 1,
            "is_error": is_error,
            "num_turns": num_turns,
            "session_id": "s",
            "total_cost_usd": 0.0,
            "usage": {},
            "result": text,
        }
    )


_NOTIFICATION = _emit(
    {
        "type": "system",
        "subtype": "task_notification",
        "task_id": "bg-1",
        "status": "completed",
        "output_file": "/tmp/bg-1.out",
        "summary": "Background command finished",
        "uuid": "n-1",
        "session_id": "s",
    }
)
_INIT = _emit({"type": "system", "subtype": "init", "session_id": "s"})
_ENVELOPE_TEXT = json.dumps(_ENVELOPE)
_REAL_TURN = [_INIT, _RAN_A_COMMAND, _text(_ENVELOPE_TEXT), _result(1, text=_ENVELOPE_TEXT)]


@pytest.fixture
def scripted_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[list[Step]], None]:
    real_open = ClaudeSdkHarness.open
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK", "1")
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)

    def install(steps: list[Step]) -> None:
        cli = bin_dir / "claude"
        cli.write_text(
            f"#!{sys.executable}\n{_CLI_SOURCE.replace('__STEPS__', json.dumps(json.dumps(steps)))}", "utf-8"
        )
        cli.chmod(cli.stat().st_mode | stat.S_IXUSR)

        def open_scripted(options: ClaudeAgentOptions) -> AbstractAsyncContextManager[HarnessSession]:
            return real_open(replace(options, cli_path=cli))

        monkeypatch.setattr(ClaudeSdkHarness, "open", staticmethod(open_scripted))

    return install


@pytest.fixture
def short_idle_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "teatree.agents.live_idle.STANDARD_IDLE_POLICY", IdlePolicy(window_seconds=_SHORT_IDLE_WINDOW_SECONDS)
    )


@pytest.fixture
def stack_skills_installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    for name in (
        "ac-django",
        "ac-python",
        "writing-plans",
        "test-driven-development",
        "rules",
        "architecture-design",
        "code",
        "interactive",
        "workspace",
    ):
        skill = home / ".claude" / "skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"---\nname: {name}\n---\n\n{name}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))


def _resume_parked_task() -> tuple[Task, TaskAttempt]:
    ticket = Ticket.objects.create(
        issue_url="https://gitlab.com/example-group/tooling/example-factory/-/work_items/473",
        overlay="t3-teatree",
    )
    PlanArtifact.record(
        ticket=ticket, plan_text="resume it", recorded_by="tests", base_sha="c" * 40, adequacy=_ADEQUACY
    )
    session = Session.objects.create(ticket=ticket, agent_id=_PARKED_SESSION)
    task = Task.objects.create(
        ticket=ticket, session=session, phase="coding", session_continuation=Task.SessionContinuation.SELF
    )
    IssuedSession.objects.create(session_id=_PARKED_SESSION, task=task)
    attempt = run_agent(task, phase="coding", overlay_skill_metadata={})
    task.refresh_from_db()
    return task, attempt


@pytest.mark.django_db
@pytest.mark.usefixtures("stack_skills_installed", "short_idle_window")
class TestAResumedRunReadsPastAReplayedTaskNotification:
    def test_the_real_turn_after_a_notification_only_result_is_the_recorded_result(
        self, scripted_cli: Callable[[list[Step]], None]
    ) -> None:
        scripted_cli([_NOTIFICATION, _INIT, _result(0), *_REAL_TURN])

        task, attempt = _resume_parked_task()

        assert attempt.exit_code == 0, attempt.error
        assert attempt.num_turns == 1
        assert attempt.result["summary"] == _ENVELOPE["summary"]
        assert task.status == Task.Status.COMPLETED, attempt.error

    def test_a_finished_run_does_not_wait_out_the_production_idle_window(
        self, scripted_cli: Callable[[list[Step]], None]
    ) -> None:
        scripted_cli([_NOTIFICATION, _INIT, _result(0), *_REAL_TURN])
        started = time.monotonic()

        _resume_parked_task()

        assert time.monotonic() - started < _LONGEST_RUN_WITHOUT_THE_PRODUCTION_WINDOW_SECONDS

    def test_two_notification_only_results_in_a_row_still_end_on_the_real_turn(
        self, scripted_cli: Callable[[list[Step]], None]
    ) -> None:
        scripted_cli([_NOTIFICATION, _INIT, _result(0), _NOTIFICATION, _INIT, _result(0), *_REAL_TURN])

        _, attempt = _resume_parked_task()

        assert attempt.exit_code == 0, attempt.error
        assert attempt.num_turns == 1

    def test_a_cli_that_exits_after_the_notification_only_result_ends_with_the_refused_resume_reason(
        self, scripted_cli: Callable[[list[Step]], None]
    ) -> None:
        scripted_cli([_NOTIFICATION, _INIT, _result(0), {"exit": 0}])

        _, attempt = _resume_parked_task()

        assert attempt.exit_code != 0
        assert attempt.error.startswith(_REFUSED_RESUME)

    def test_a_cli_that_stays_silent_after_the_notification_only_result_ends_at_the_runtime_ceiling(
        self, scripted_cli: Callable[[list[Step]], None]
    ) -> None:
        scripted_cli([_NOTIFICATION, _INIT, _result(0)])

        with patch.object(runner_mod, "WATCHDOG_MAX_RUNTIME_SECONDS", 2):
            _, attempt = _resume_parked_task()

        assert attempt.exit_code != 0
        assert "runtime ceiling" in attempt.error

    def test_a_zero_turn_result_with_no_notification_is_read_past_too(
        self, scripted_cli: Callable[[list[Step]], None]
    ) -> None:
        scripted_cli([_INIT, _result(0), *_REAL_TURN])

        _, attempt = _resume_parked_task()

        assert attempt.exit_code == 0, attempt.error
        assert attempt.num_turns == 1

    def test_a_zero_turn_error_result_after_a_notification_is_terminal(
        self, scripted_cli: Callable[[list[Step]], None]
    ) -> None:
        scripted_cli([_NOTIFICATION, _INIT, _result(0, text=_DECLINED, is_error=True), *_REAL_TURN])

        _, attempt = _resume_parked_task()

        assert attempt.exit_code != 0
        assert attempt.error == f"result_error: subtype=success — {_DECLINED}"

    def test_a_notification_inside_a_real_turn_ends_the_run_at_that_turns_result(
        self, scripted_cli: Callable[[list[Step]], None]
    ) -> None:
        later = [_INIT, _text("a later turn"), _result(2, text="a later turn")]
        scripted_cli(
            [_INIT, _NOTIFICATION, _RAN_A_COMMAND, _text(_ENVELOPE_TEXT), _result(1, text=_ENVELOPE_TEXT), *later]
        )

        _, attempt = _resume_parked_task()

        assert attempt.exit_code == 0, attempt.error
        assert attempt.num_turns == 1


class TestAnOperatorSteerWhileTheFollowOnStarts:
    def test_it_is_not_refused_as_a_turn_that_ended(
        self, scripted_cli: Callable[[list[Step]], None], tmp_path: Path
    ) -> None:
        follow_on_may_start = tmp_path / "follow-on-may-start"
        scripted_cli([_NOTIFICATION, _INIT, _result(0), {"await_file": str(follow_on_may_start)}, *_REAL_TURN])

        refusal = asyncio.run(_steer_while_the_notification_result_is_held(follow_on_may_start))

        assert refusal.code is RejectCode.NOT_ACCEPTED_IN_TIME


async def _steer_while_the_notification_result_is_held(follow_on_may_start: Path) -> SteerRejectedError:
    async with ClaudeSdkHarness.open(ClaudeAgentOptions()) as session:
        assert isinstance(session, ClaudeSdkSession)
        await session.query("continue")
        init_seen = asyncio.Event()

        async def drain() -> None:
            async for message in session.receive_response():
                if isinstance(message, SystemMessage) and message.subtype == "init":
                    init_seen.set()

        draining = asyncio.create_task(drain())
        await init_seen.wait()
        await asyncio.sleep(0.3)
        with pytest.raises(SteerRejectedError) as refused:
            await session.steer("also check the deploy", input_id="steer-1", wait=0.2)
        await asyncio.to_thread(follow_on_may_start.touch)
        await draining
    return refused.value
