# test-path: cross-cutting — exercises the public hook router for attended owner decisions.
"""An attended final reply raises owner decisions through the question tool, never in prose."""

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

import hooks.scripts.owner_question_gate as owner_gate
from hooks.scripts import state_files, structured_question_gate
from tests._control_store import ControlStore
from tests._gate_escape_audit import audited_escape

_ROUTER = Path(__file__).resolve().parents[1] / "hooks/scripts/hook_router.py"
_DISPATCHED = {"T3_DISPATCHED_AGENT": "1"}


@pytest.fixture(autouse=True)
def _isolated_hook_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state_files, "STATE_DIR", tmp_path / "state")


def _transcript(tmp_path: Path, *, final: str = "") -> Path:
    path = tmp_path / "turn.jsonl"
    entries = [
        {
            "type": "user",
            "timestamp": datetime.now(UTC).isoformat(),
            "message": {"role": "user", "content": [{"type": "text", "text": "Please handle this."}]},
        }
    ]
    if final:
        entries.append(
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": final}]}}
        )
    path.write_text("\n".join(json.dumps(entry) for entry in entries) + "\n", encoding="utf-8")
    return path


def _scheduled_transcript(tmp_path: Path) -> Path:
    transcript = tmp_path / "scheduled.jsonl"
    entry = {
        "type": "user",
        "turnOrigin": "scheduled",
        "timestamp": datetime.now(UTC).isoformat(),
        "message": {"role": "user", "content": [{"type": "text", "text": "run the loop"}]},
    }
    transcript.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    return transcript


def _run_hook(
    tmp_path: Path, event: str, payload: dict, *, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    ambient = {key: value for key, value in os.environ.items() if key != "T3_DISPATCHED_AGENT"}
    hermetic = {
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "T3_HOOK_STATE_DIR": str(tmp_path / "hooks"),
        "FACTORY_CLAUDE_STATUSLINE_STATE_DIR": str(tmp_path / "hooks"),
        "T3_LOOP_REGISTRY_DIR": str(tmp_path / "loops"),
    }
    return subprocess.run(
        [sys.executable, str(_ROUTER), "--event", event],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=False,
        timeout=20,
        env=ambient | hermetic | (env or {}),
        cwd=_ROUTER.parents[2],
    )


def _ask(question: str, *, options: list[dict] | None = None) -> dict:
    return {
        "header": "Merge",
        "question": question,
        "options": options
        if options is not None
        else [
            {"label": "Merge", "description": "I merge it now."},
            {"label": "Wait", "description": "I wait for review."},
        ],
    }


def test_attended_final_decision_list_blocks(tmp_path: Path) -> None:
    transcript = _transcript(tmp_path)
    result = _run_hook(
        tmp_path,
        "Stop",
        {
            "session_id": "owner-turn",
            "transcript_path": str(transcript),
            "last_assistant_message": "Needs you:\n- Which branch should I use?\n- Should I merge after review?",
        },
    )

    assert result.returncode == 0
    assert json.loads(result.stdout)["decision"] == "block"
    assert "question tool" in json.loads(result.stdout)["reason"].lower()


def test_two_separate_questions_and_clean_reply_pass(tmp_path: Path) -> None:
    transcript = _transcript(tmp_path)
    payload = {"session_id": "owner-turn", "transcript_path": str(transcript)}
    first = _run_hook(
        tmp_path,
        "PreToolUse",
        payload | {"tool_name": "AskUserQuestion", "tool_input": {"questions": [_ask("Merge this now?")]}},
    )
    second = _run_hook(
        tmp_path,
        "PreToolUse",
        payload | {"tool_name": "AskUserQuestion", "tool_input": {"questions": [_ask("Use the main branch?")]}},
    )
    stop = _run_hook(tmp_path, "Stop", payload | {"last_assistant_message": "I have your answers and will proceed."})

    assert (first.returncode, second.returncode, stop.returncode) == (0, 0, 0)
    assert not first.stdout
    assert not second.stdout
    assert not stop.stdout


def test_normal_status_reply_passes(tmp_path: Path) -> None:
    transcript = _transcript(tmp_path)
    result = _run_hook(
        tmp_path,
        "Stop",
        {
            "session_id": "owner-turn",
            "transcript_path": str(transcript),
            "last_assistant_message": (
                "Since 09:12 · all overlays\nNeeds you\n"
                "  - Q12: Merge the release branch now? — answer in its Slack thread"
            ),
        },
    )

    assert result.returncode == 0
    assert not result.stdout


def test_stop_uses_transcript_when_final_message_is_missing(tmp_path: Path) -> None:
    transcript = _transcript(tmp_path, final="Needs input:\n- Which branch?\n- Merge after review?")
    result = _run_hook(tmp_path, "Stop", {"session_id": "owner-turn", "transcript_path": str(transcript)})

    assert result.returncode == 0
    assert json.loads(result.stdout)["decision"] == "block"


def test_whitespace_final_message_uses_transcript(tmp_path: Path) -> None:
    transcript = _transcript(tmp_path, final=_DECISION_LIST)
    result = _run_hook(
        tmp_path,
        "Stop",
        {"session_id": "owner-turn", "transcript_path": str(transcript), "last_assistant_message": " \n "},
    )

    assert json.loads(result.stdout)["decision"] == "block"


def test_dispatched_final_reply_is_not_blocked(tmp_path: Path) -> None:
    transcript = _transcript(tmp_path)
    result = _run_hook(
        tmp_path,
        "Stop",
        {
            "session_id": "agent-turn",
            "transcript_path": str(transcript),
            "last_assistant_message": "Needs you:\n- Which branch?\n- Merge after review?",
        },
        env=_DISPATCHED,
    )

    assert result.returncode == 0
    assert not result.stdout


def test_stop_refire_does_not_block_again(tmp_path: Path) -> None:
    transcript = _transcript(tmp_path)
    result = _run_hook(
        tmp_path,
        "Stop",
        {
            "session_id": "owner-turn",
            "transcript_path": str(transcript),
            "stop_hook_active": True,
            "last_assistant_message": "Needs you:\n- Which branch?\n- Merge after review?",
        },
    )

    assert result.returncode == 0
    assert not result.stdout


def test_last_assistant_message_wins_over_lagging_transcript(tmp_path: Path) -> None:
    transcript = _transcript(tmp_path, final="Needs you:\n- Which branch?\n- Merge after review?")
    result = _run_hook(
        tmp_path,
        "Stop",
        {
            "session_id": "owner-turn",
            "transcript_path": str(transcript),
            "last_assistant_message": "I have your answer and will proceed.",
        },
    )

    assert result.returncode == 0
    assert not result.stdout


_DECISION_LIST = "Needs you:\n- Which branch should I use?\n- Should I merge after review?"


def test_loop_driven_final_reply_is_not_bounced_to_the_question_tool(tmp_path: Path) -> None:
    transcript = _scheduled_transcript(tmp_path)
    result = _run_hook(
        tmp_path,
        "Stop",
        {"session_id": "loop-turn", "transcript_path": str(transcript), "last_assistant_message": _DECISION_LIST},
    )

    assert result.returncode == 0
    assert "OWNER DECISION GATE" not in result.stdout


def test_text_list_the_owner_asked_for_after_rejecting_a_question_passes(tmp_path: Path) -> None:
    now = datetime.now(UTC).isoformat()
    ask = {"type": "tool_use", "id": "toolu_1", "name": "AskUserQuestion", "input": {"questions": [_ask("Merge?")]}}
    entries = [
        {"type": "assistant", "message": {"role": "assistant", "content": [ask]}},
        {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1"}]}},
        {
            "type": "user",
            "timestamp": now,
            "message": {"role": "user", "content": [{"type": "text", "text": "None of these, list them as text."}]},
        },
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": _DECISION_LIST}]}},
    ]
    transcript = tmp_path / "rejected.jsonl"
    transcript.write_text("\n".join(json.dumps(entry) for entry in entries) + "\n", encoding="utf-8")

    result = _run_hook(
        tmp_path,
        "Stop",
        {"session_id": "owner-turn", "transcript_path": str(transcript), "last_assistant_message": _DECISION_LIST},
    )

    assert result.returncode == 0
    assert not result.stdout


def test_classifier_denial_explanation_passes(tmp_path: Path) -> None:
    transcript = _transcript(tmp_path)
    text = "The write was denied by the classifier.\n" + _DECISION_LIST
    result = _run_hook(
        tmp_path,
        "Stop",
        {"session_id": "owner-turn", "transcript_path": str(transcript), "last_assistant_message": text},
    )

    assert result.returncode == 0
    assert not result.stdout


def test_legacy_token_does_not_let_the_final_reply_end(tmp_path: Path) -> None:
    transcript = _transcript(tmp_path)
    text = _DECISION_LIST + "\n[owner-question-ok: the owner asked for this list in text]"
    result = _run_hook(
        tmp_path,
        "Stop",
        {"session_id": "owner-turn", "transcript_path": str(transcript), "last_assistant_message": text},
    )

    assert result.returncode == 0
    assert json.loads(result.stdout)["decision"] == "block"


def test_a_stored_false_switch_row_does_not_let_the_final_reply_through(
    tmp_path: Path, control_store: ControlStore
) -> None:
    transcript = _transcript(tmp_path)
    control_store.set_settings({"owner_question_gate_enabled": False})

    stop = _run_hook(
        tmp_path,
        "Stop",
        {"session_id": "owner-turn", "transcript_path": str(transcript), "last_assistant_message": _DECISION_LIST},
    )

    assert stop.returncode == 0
    assert json.loads(stop.stdout)["decision"] == "block"


@pytest.mark.parametrize(
    "text",
    [
        "Needs you: (none)",
        "Needs you: —",
        "Needs you: no",
        "Needs you: all clear",
        "Waiting on you: 0",
        "Needs you:",
        "Waiting on you: zero",
    ],
)
def test_empty_owner_labels_pass_through_router(tmp_path: Path, text: str) -> None:
    transcript = _transcript(tmp_path)
    result = _run_hook(
        tmp_path,
        "Stop",
        {"session_id": "owner-turn", "transcript_path": str(transcript), "last_assistant_message": text},
    )

    assert result.returncode == 0
    assert not result.stdout


@pytest.mark.parametrize(
    "text",
    [
        "Review done. Pull requests that are ok to merge:\n- First\n- Second",
        "If you want me to look later, here are the logs:\n- First\n- Second",
    ],
)
def test_status_intro_with_two_bullets_passes_router(tmp_path: Path, text: str) -> None:
    transcript = _transcript(tmp_path)
    result = _run_hook(
        tmp_path,
        "Stop",
        {"session_id": "owner-turn", "transcript_path": str(transcript), "last_assistant_message": text},
    )

    assert result.returncode == 0
    assert not result.stdout


@pytest.mark.parametrize(
    "text", ["Your call — I went with the smaller change and pushed it.", "Approve? Answered yes."]
)
def test_label_recaps_pass_router(tmp_path: Path, text: str) -> None:
    transcript = _transcript(tmp_path)
    result = _run_hook(
        tmp_path,
        "Stop",
        {"session_id": "owner-turn", "transcript_path": str(transcript), "last_assistant_message": text},
    )

    assert result.returncode == 0
    assert not result.stdout


@pytest.mark.parametrize(
    "text",
    [
        "Needs you: none; choose the branch.",
        "Needs you: none; please choose the branch.",
        "Needs you \u2013 pick one:\n- Merge now\n- Wait for review",
    ],
)
def test_owner_label_with_real_decision_blocks_router(tmp_path: Path, text: str) -> None:
    transcript = _transcript(tmp_path)
    result = _run_hook(
        tmp_path,
        "Stop",
        {"session_id": "owner-turn", "transcript_path": str(transcript), "last_assistant_message": text},
    )

    assert result.returncode == 0
    assert json.loads(result.stdout)["decision"] == "block"


def test_stop_attended_check_is_read_once_per_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("T3_DISPATCHED_AGENT", raising=False)
    reads = 0

    def live(_data: dict) -> bool:
        nonlocal reads
        reads += 1
        return True

    monkeypatch.setattr(owner_gate, "_is_live_user_turn", live)
    data = {"last_assistant_message": _DECISION_LIST}

    structured_question_gate.handle_enforce_structured_question(data)
    owner_gate.handle_block_decision_prose(data)

    assert reads == 1


def test_attended_question_tool_call_is_never_refused_for_its_wording(tmp_path: Path) -> None:
    sentence = "Question 4 is about the merge order of the three open requests and what each one changes. "
    card = {
        "header": "Question 4 with ticket 42",
        "question": sentence * 6 + "Which one should go first?",
        "options": [
            {"label": "Merge the first request before the other two today", "description": "word " * 40},
            {"label": "Wait", "description": "I wait for the review."},
            {"label": "Hold", "description": "I hold all three."},
        ],
    }
    result = _run_hook(
        tmp_path,
        "PreToolUse",
        {
            "session_id": "owner-turn",
            "transcript_path": str(_transcript(tmp_path)),
            "tool_name": "AskUserQuestion",
            "tool_input": {"questions": [card, _ask("Use the main branch?")]},
        },
    )

    assert len(card["question"]) > 500
    assert result.returncode == 0
    assert "OWNER QUESTION GATE" not in result.stdout + result.stderr
    assert "owner-question-fit" not in result.stdout + result.stderr


@pytest.mark.parametrize("recorded", [False, True])
def test_final_reply_escape_requires_an_audit(*, recorded: bool, capsys: pytest.CaptureFixture[str]) -> None:
    data = {
        "last_assistant_message": "Needs you: merge this now?\n[gate-escape:owner-question-decision: fixture]",
    }
    with (
        patch.object(owner_gate, "_dispatched_agent", return_value=False),
        patch.object(owner_gate, "_owner_reads_this_turn", return_value=True),
        patch.object(owner_gate, "sanctioned_prose", return_value=False),
        patch.object(owner_gate, "find_decision_prose", return_value="merge this now?"),
        audited_escape(data, recorded=recorded, event="Stop") as requests,
    ):
        blocked = owner_gate.handle_block_decision_prose(data)

    assert (blocked is True) is not recorded
    assert [request["gate"] for request in requests] == ["owner-question-decision"]
    if recorded:
        assert "recorded for this action" in capsys.readouterr().err
