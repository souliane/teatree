"""A run's stream capture, and which endings count as a run cut short."""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    RateLimitEvent,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
)
from claude_agent_sdk._internal.message_parser import parse_message

from teatree.agents.claude_sdk_session import ClaudeSdkSession, LiveInputQueue
from teatree.agents.runner_failure_taxonomy import limit_match
from teatree.agents.runner_outcomes import failure_reason
from teatree.agents.runner_stream import HarnessOutcome, StreamCapture, _collect
from teatree.llm.anthropic_limits import LimitCause
from tests.teatree_agents._sdk_fake import (
    ScriptedResponseClient,
    assistant_text,
    assistant_tool_use,
    rate_limit_event,
    result_message,
)

_COMPACT_BOUNDARY_FIXTURE = (
    Path(__file__).resolve().parents[1] / "fixtures" / "claude_cli" / "2.1.300-compact-boundary.json"
)


def test_collect_ignores_an_early_ack_and_keeps_the_real_result() -> None:
    client = ScriptedResponseClient(
        [result_message(num_turns=0), assistant_text("real answer"), result_message(num_turns=2)]
    )
    session = ClaudeSdkSession(client, LiveInputQueue())

    outcome = replace(asyncio.run(_collect(session, "continue")), resumed=True)

    assert outcome.agent_text == "real answer"
    assert outcome.result_message is not None
    assert outcome.result_message.num_turns == 2
    assert failure_reason(outcome) is None
    assert client.prompts == ["continue"]


@pytest.mark.parametrize(
    ("windows", "cause"),
    [
        pytest.param(
            [rate_limit_event("five_hour"), rate_limit_event("five_hour", status="allowed")],
            None,
            id="rejection-cleared-by-a-later-allowed-event",
        ),
        pytest.param([rate_limit_event("five_hour", overage_status="allowed")], None, id="rejection-run-on-overage"),
        pytest.param(
            [
                rate_limit_event("seven_day"),
                rate_limit_event("five_hour"),
                rate_limit_event("five_hour", status="allowed_warning"),
            ],
            None,
            id="a-later-allowed-event-clears-every-earlier-rejection",
        ),
        pytest.param(
            [rate_limit_event("five_hour"), rate_limit_event(None, status="allowed")],
            None,
            id="an-allowed-event-naming-no-window-clears-the-rejection",
        ),
        pytest.param(
            [rate_limit_event("five_hour"), rate_limit_event("seven_day", status="allowed")],
            None,
            id="an-allowed-event-naming-another-window-clears-the-rejection",
        ),
        pytest.param([rate_limit_event("five_hour")], LimitCause.SUBSCRIPTION_SESSION, id="rejection-never-cleared"),
    ],
)
def test_only_a_rejection_still_standing_makes_a_later_error_a_limit_hit(
    windows: list[RateLimitEvent], cause: LimitCause | None
) -> None:
    error = result_message(subtype="error_during_execution", is_error=True, result="The run could not complete.")
    client = ScriptedResponseClient([assistant_text("working"), *windows, error])

    outcome = asyncio.run(_collect(ClaudeSdkSession(client, LiveInputQueue()), "go"))

    match = limit_match(outcome.result_message, outcome.rate_limit_info)
    assert (match.cause if match is not None else None) is cause


def test_stalled_ack_is_cancelled_without_a_refused_resume_result() -> None:
    ack = result_message(num_turns=0)

    class StalledClient(ScriptedResponseClient):
        async def receive_response(self) -> AsyncIterator[object]:
            self.receive_calls += 1
            yield ack
            await asyncio.Event().wait()

    client = StalledClient([])
    inputs = LiveInputQueue()
    capture = StreamCapture()
    session = ClaudeSdkSession(client, inputs)

    async def run() -> None:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(_collect(session, "continue", capture), timeout=0.1)

    asyncio.run(run())
    assert client.receive_calls == 1
    assert capture.result_message is None
    assert inputs._ended is None


def _cli_assistant_line(text: str, **fields: object) -> dict[str, object]:
    return {
        "type": "assistant",
        "message": {"model": "<synthetic>", "content": [{"type": "text", "text": text}]},
        "session_id": "s1",
        **fields,
    }


class TestTheCliErrorMark:
    def test_the_mark_of_the_last_top_level_message_reaches_the_outcome_through_the_sdk_parser(self) -> None:
        capture = StreamCapture()
        for line in (
            _cli_assistant_line("a sub-agent hit a limit", error="rate_limit", parent_tool_use_id="tool-1"),
            _cli_assistant_line("Claude usage limit reached", error="rate_limit"),
        ):
            capture.observe(parse_message(line))

        assert capture.outcome().provider_error == "rate_limit"

    def test_a_later_unmarked_message_clears_an_earlier_mark(self) -> None:
        capture = StreamCapture()
        for line in (_cli_assistant_line("API Error: 529", error="server_error"), _cli_assistant_line("retried")):
            capture.observe(parse_message(line))

        assert capture.outcome().provider_error == ""

    def test_a_sub_agent_mark_alone_marks_nothing(self) -> None:
        capture = StreamCapture()
        capture.observe(parse_message(_cli_assistant_line("x", error="rate_limit", parent_tool_use_id="tool-1")))

        assert capture.outcome().provider_error == ""


class TestStreamCapture:
    def test_it_hands_over_everything_observed_before_the_run_was_cut_off(self) -> None:
        capture = StreamCapture()
        for message in (
            assistant_tool_use(),
            assistant_text("first"),
            rate_limit_event("five_hour"),
            assistant_text("second"),
        ):
            capture.observe(message)

        outcome = capture.outcome(stuck_reason="runtime ceiling exceeded")

        assert outcome.agent_text == "first\nsecond"
        assert outcome.tool_calls == 1
        assert outcome.rate_limit_info is not None
        assert outcome.result_message is None
        assert outcome.stuck_reason == "runtime ceiling exceeded"

    def test_a_window_that_was_not_rejected_is_not_kept(self) -> None:
        capture = StreamCapture()

        capture.observe(rate_limit_event("five_hour", status="allowed"))

        assert capture.outcome().rate_limit_info is None

    def test_the_terminal_result_is_kept(self) -> None:
        capture = StreamCapture()

        capture.observe(result_message(session_id="s1"))

        result = capture.outcome().result_message
        assert result is not None
        assert result.session_id == "s1"

    def test_the_init_session_id_survives_an_interruption_without_a_result(self) -> None:
        capture = StreamCapture()
        capture.observe(SystemMessage(subtype="init", data={"session_id": "0f1e2d3c-4b5a-4968-8776-655443322110"}))

        outcome = capture.outcome(stuck_reason="operator pause")

        assert outcome.result_message is None
        assert outcome.session_id == "0f1e2d3c-4b5a-4968-8776-655443322110"

    def test_a_model_fallback_is_kept_and_other_system_events_are_not(self) -> None:
        fallback = {
            "subtype": "model_fallback",
            "original_model": "claude-opus-5-5",
            "fallback_model": "claude-sonnet-5",
        }
        capture = StreamCapture()

        capture.observe(SystemMessage(subtype="init", data={"subtype": "init"}))
        capture.observe(SystemMessage(subtype="model_fallback", data=fallback))

        assert capture.outcome().model_fallbacks == (fallback,)
        assert capture.outcome().model_fell_back
        assert not StreamCapture().outcome().model_fell_back

    def test_each_compact_boundary_frame_is_one_compaction(self) -> None:
        capture = StreamCapture()
        capture.observe(SystemMessage(subtype="init", data={"subtype": "init"}))
        assert capture.compactions == 0

        capture.observe(SystemMessage(subtype="compact_boundary", data={"compact_metadata": {"trigger": "auto"}}))
        capture.observe(SystemMessage(subtype="compact_boundary", data={"compact_metadata": {"trigger": "auto"}}))

        assert capture.compactions == 2

    def test_a_recorded_cli_compact_boundary_frame_is_one_compaction(self) -> None:
        recorded = json.loads(_COMPACT_BOUNDARY_FIXTURE.read_text())["compact_boundary_frame"]
        capture = StreamCapture()

        capture.observe(SystemMessage(subtype=recorded["subtype"], data=recorded))

        assert capture.compactions == 1
        assert recorded["compact_metadata"]["trigger"] == "auto"

    def test_the_conversation_size_is_the_last_main_thread_request(self) -> None:
        capture = StreamCapture()
        for message in (
            _usage_message((5, 100_000, 2_000, 500)),
            _usage_message((3, 150_000, 1_000, 200)),
            _usage_message((9, 900_000, 9, 9), parent_tool_use_id="sub"),
            _usage_message((0, 0, 0, 0), model="<synthetic>"),
        ):
            capture.observe(message)

        assert capture.outcome().context_tokens == 3 + 150_000 + 1_000 + 200

    def test_a_run_that_reported_no_usage_has_no_measured_size(self) -> None:
        capture = StreamCapture()

        capture.observe(AssistantMessage(content=[TextBlock(text="hi")], model="claude-opus-5-5"))

        assert capture.outcome().context_tokens is None

    def test_skill_tool_receipt_captures_only_the_requested_name(self) -> None:
        capture = StreamCapture()
        capture.observe(
            AssistantMessage(
                content=[ToolUseBlock(id="s1", name="Skill", input={"skill": "t3:code", "secret": "omit"})],
                model="claude-opus-4-8[1m]",
            )
        )
        assert capture.outcome().observed_skill_loads == ()
        capture.observe(AssistantMessage(content=[ToolResultBlock(tool_use_id="s1", content="loaded")], model=""))

        assert capture.outcome().observed_skill_loads == ("code",)

    def test_full_skill_file_read_is_an_observed_load_without_retaining_its_path(self, tmp_path: Path) -> None:
        skill_path = tmp_path / "code" / "SKILL.md"
        skill_path.parent.mkdir()
        skill_path.write_text("Complete skill instructions\nsecond line\n", encoding="utf-8")
        capture = StreamCapture()
        capture.observe(
            AssistantMessage(
                content=[ToolUseBlock(id="r1", name="Read", input={"file_path": str(skill_path)})],
                model="claude-opus-4-8[1m]",
            )
        )
        with patch("teatree.agents.runner_stream.harness_skills_dirs", return_value=[tmp_path]):
            capture.observe(
                AssistantMessage(
                    content=[ToolResultBlock(tool_use_id="r1", content=skill_path.read_text(encoding="utf-8"))],
                    model="",
                )
            )

        assert capture.outcome().observed_skill_loads == ("code",)

    def test_a_shell_cat_of_the_full_skill_body_is_an_observed_load(self, tmp_path: Path) -> None:
        skill_path = tmp_path / "code" / "SKILL.md"
        skill_path.parent.mkdir()
        skill_path.write_text("Complete skill instructions\nsecond line\n", encoding="utf-8")
        capture = StreamCapture()
        with patch("teatree.agents.runner_stream.harness_skills_dirs", return_value=[tmp_path]):
            capture.observe(
                AssistantMessage(
                    content=[
                        ToolUseBlock(id="c1", name="Bash", input={"command": f"cat {skill_path}"}),
                        ToolResultBlock(tool_use_id="c1", content=skill_path.read_text(encoding="utf-8")),
                    ],
                    model="",
                )
            )

        assert capture.outcome().observed_skill_loads == ("code",)

    def test_shell_output_without_a_direct_full_skill_read_is_not_evidence(self, tmp_path: Path) -> None:
        skill_path = tmp_path / "code" / "SKILL.md"
        skill_path.parent.mkdir()
        skill_path.write_text("Complete skill instructions\nsecond line\n", encoding="utf-8")
        capture = StreamCapture()
        for tool_id, command in (("partial", f"cat {skill_path}"), ("other", f"echo {skill_path}")):
            capture.observe(
                AssistantMessage(content=[ToolUseBlock(id=tool_id, name="Bash", input={"command": command})], model="")
            )
        with patch("teatree.agents.runner_stream.harness_skills_dirs", return_value=[tmp_path]):
            capture.observe(
                AssistantMessage(
                    content=[ToolResultBlock(tool_use_id="partial", content="Complete skill instructions\n")], model=""
                )
            )
            capture.observe(
                AssistantMessage(
                    content=[ToolResultBlock(tool_use_id="other", content=skill_path.read_text(encoding="utf-8"))],
                    model="",
                )
            )

        assert capture.outcome().observed_skill_loads == ()

    def test_partial_or_wrong_skill_read_does_not_claim_a_load(self, tmp_path: Path) -> None:
        expected = tmp_path / "code" / "SKILL.md"
        expected.parent.mkdir()
        expected.write_text("First line\nSecond line\n", encoding="utf-8")
        wrong = tmp_path / "other" / "code" / "SKILL.md"
        wrong.parent.mkdir(parents=True)
        wrong.write_text(expected.read_text(encoding="utf-8"), encoding="utf-8")
        capture = StreamCapture()
        for tool_id, path in (("partial", expected), ("wrong", wrong)):
            capture.observe(
                AssistantMessage(
                    content=[ToolUseBlock(id=tool_id, name="Read", input={"file_path": str(path)})], model=""
                )
            )
        with patch("teatree.agents.runner_stream.harness_skills_dirs", return_value=[tmp_path]):
            capture.observe(
                AssistantMessage(content=[ToolResultBlock(tool_use_id="partial", content="First line\n")], model="")
            )
            capture.observe(
                AssistantMessage(
                    content=[ToolResultBlock(tool_use_id="wrong", content="First line\nSecond line\n")], model=""
                )
            )

        assert capture.outcome().observed_skill_loads == ()

    def test_failed_or_unmatched_tool_result_does_not_claim_a_skill_load(self) -> None:
        capture = StreamCapture()
        capture.observe(
            AssistantMessage(content=[ToolUseBlock(id="s1", name="Skill", input={"skill": "code"})], model="")
        )
        capture.observe(AssistantMessage(content=[ToolResultBlock(tool_use_id="other", content="loaded")], model=""))
        capture.observe(
            AssistantMessage(content=[ToolResultBlock(tool_use_id="s1", content="not found", is_error=True)], model="")
        )

        assert capture.outcome().observed_skill_loads == ()


class TestNumberedSkillRead:
    body = """First instruction
Second instruction
Third instruction

Fifth instruction
Sixth instruction
Seventh instruction
Eighth instruction
Ninth instruction
Tenth instruction
Eleventh instruction
Twelfth instruction
3\tcolumns
"""

    @classmethod
    def numbered_lines(cls, *, padded: bool) -> list[str]:
        width = 6 if padded else 1
        return [f"{number:>{width}}\t{line}" for number, line in enumerate(cls.body.splitlines(), start=1)]

    @classmethod
    def observed_loads(cls, tmp_path: Path, content: str) -> tuple[str, ...]:
        skill_path = tmp_path / "code" / "SKILL.md"
        skill_path.parent.mkdir()
        skill_path.write_text(cls.body, encoding="utf-8")
        capture = StreamCapture()
        capture.observe(
            AssistantMessage(
                content=[ToolUseBlock(id="read", name="Read", input={"file_path": str(skill_path)})], model=""
            )
        )
        with patch("teatree.agents.runner_stream.harness_skills_dirs", return_value=[tmp_path]):
            capture.observe(AssistantMessage(content=[ToolResultBlock(tool_use_id="read", content=content)], model=""))
        return capture.outcome().observed_skill_loads

    @pytest.mark.parametrize("read_format", ["cli-unpadded", "cat-n-padded", "no-final-newline"])
    def test_a_complete_numbered_read_is_an_observed_load(self, tmp_path: Path, read_format: str) -> None:
        lines = self.numbered_lines(padded=read_format != "cli-unpadded")
        if read_format == "cli-unpadded":
            lines.append(f"{len(lines) + 1}\t")
        content = "\n".join(lines) + ("" if read_format == "no-final-newline" else "\n")

        assert self.observed_loads(tmp_path, content) == ("code",)

    @pytest.mark.parametrize("missing", ["cut-after-line-10", "middle-line-dropped", "starts-at-line-11"])
    def test_a_numbered_read_missing_any_line_is_not_a_load(self, tmp_path: Path, missing: str) -> None:
        lines = self.numbered_lines(padded=False)
        if missing == "cut-after-line-10":
            lines = lines[:10]
        elif missing == "middle-line-dropped":
            del lines[5]
        else:
            lines = lines[10:]

        assert self.observed_loads(tmp_path, "\n".join(lines) + "\n") == ()

    def test_a_numbered_read_with_extra_text_before_the_first_line_is_not_a_load(self, tmp_path: Path) -> None:
        lines = self.numbered_lines(padded=False)
        lines[0] = lines[0].replace("First instruction", "extra First instruction")

        assert self.observed_loads(tmp_path, "\n".join(lines) + "\n") == ()


def _outcome(*, result: ResultMessage | None = None, stuck_reason: str | None = None, **flags: bool) -> HarnessOutcome:
    return HarnessOutcome(agent_text="", result_message=result, stuck_reason=stuck_reason, **flags)


@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param(_outcome(stuck_reason="runtime ceiling exceeded"), id="runtime-ceiling"),
        pytest.param(_outcome(result=result_message(subtype="error_max_turns", is_error=True)), id="turn-ceiling"),
        pytest.param(_outcome(result=result_message(is_error=True, result="Prompt is too long")), id="context-full"),
        pytest.param(_outcome(compaction_stopped=True), id="compaction-blocked"),
        pytest.param(_outcome(stuck_reason="checkpoint: quiescing", checkpointed=True), id="deploy-checkpoint"),
    ],
)
def test_a_ceiling_a_full_window_or_a_blocked_compaction_cuts_a_run_short(outcome: HarnessOutcome) -> None:
    assert outcome.cut_short


class TestToolInFlight:
    def test_a_tool_call_is_in_flight_until_its_result_arrives(self) -> None:
        capture = StreamCapture()
        assert capture.tool_in_flight is False

        capture.observe(assistant_tool_use("Bash", tool_id="t1"))
        assert capture.tool_in_flight is True

        capture.observe(AssistantMessage(content=[ToolResultBlock(tool_use_id="t1", content="ok")], model=""))
        assert capture.tool_in_flight is False

    def test_a_result_for_another_call_leaves_the_open_one_in_flight(self) -> None:
        capture = StreamCapture()
        capture.observe(assistant_tool_use("Bash", tool_id="t1"))

        capture.observe(AssistantMessage(content=[ToolResultBlock(tool_use_id="t2", content="ok")], model=""))

        assert capture.tool_in_flight is True

    def test_the_drain_and_the_operator_read_one_tracker_of_the_open_calls(self) -> None:
        capture = StreamCapture()
        steps = [
            (assistant_tool_use("Bash", tool_id="t1"), "Bash"),
            (assistant_tool_use("Read", tool_id="t2"), "Bash"),
            (AssistantMessage(content=[ToolResultBlock(tool_use_id="t1", content="ok")], model=""), "Read"),
            (AssistantMessage(content=[ToolResultBlock(tool_use_id="t9", content="ok")], model=""), "Read"),
            (AssistantMessage(content=[ToolResultBlock(tool_use_id="t2", content="ok")], model=""), None),
        ]

        for message, awaited in steps:
            capture.observe(message)
            assert (capture.open_tool[0] if capture.open_tool else None) == awaited
            assert capture.tool_in_flight is (awaited is not None)


@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param(_outcome(result=result_message()), id="clean-result"),
        pytest.param(_outcome(result=result_message(is_error=True, result="boom")), id="ordinary-error"),
        pytest.param(_outcome(stuck_reason="lease lost for task 1", lease_lost=True), id="lease-lost"),
    ],
)
def test_a_clean_run_an_ordinary_error_or_a_lost_lease_is_not_cut_short(outcome: HarnessOutcome) -> None:
    assert not outcome.cut_short


def _usage_message(
    context: tuple[int, int, int, int], *, model: str = "claude-opus-5-5", parent_tool_use_id: str | None = None
) -> AssistantMessage:
    input_tokens, cache_read, cache_write, output = context
    return AssistantMessage(
        content=[TextBlock(text="step")],
        model=model,
        parent_tool_use_id=parent_tool_use_id,
        usage={
            "input_tokens": input_tokens,
            "cache_read_input_tokens": cache_read,
            "cache_creation_input_tokens": cache_write,
            "output_tokens": output,
        },
    )
