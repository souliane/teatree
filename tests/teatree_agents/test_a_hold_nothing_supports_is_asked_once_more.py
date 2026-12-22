"""A reviewer whose hold rests only on what he read is asked once, in the same run, to show it or to correct it."""

import asyncio
import json
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from django.test import TestCase

from teatree.agents._runner_options import _build_options
from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.models import Session, Task, Ticket
from tests.teatree_core._self_review_helpers import author_ticket, self_review_result
from tests.teatree_core._unproved_blocker_cases import OPTIONAL_WORDING, READ_ONLY_BLOCKERS, SHOWN_IN_CODE

if TYPE_CHECKING:
    from claude_agent_sdk.types import HookContext, StopHookInput


class TestTheReviewIsAskedOnceMore(TestCase):
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ticket = author_ticket()
        self.task = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="review"), phase="reviewing"
        )
        options = _build_options(self.task, "", phase="reviewing", skills=[])
        [matcher] = options.hooks["Stop"]
        [self.stop] = matcher.hooks

    def _end_turn(self, verdict: str, *findings: dict[str, object], checks: str = "pending") -> str:
        """What the reviewer is told when it ends its turn on this answer; empty when the turn may end."""
        result = self_review_result(verdict, findings=list(findings))
        cast("dict[str, Any]", result["review_verdict"])["gh_verify_result"] = checks
        block = {"type": "text", "text": json.dumps(result)}
        transcript = self.folder / "transcript.jsonl"
        transcript.write_text(
            json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [block]}}), encoding="utf-8"
        )
        stop_input = cast(
            "StopHookInput", {"hook_event_name": "Stop", "transcript_path": str(transcript), "stop_hook_active": False}
        )
        answer = asyncio.run(self.stop(stop_input, None, cast("HookContext", object())))
        return str(cast("dict[str, Any]", answer).get("reason", ""))

    def test_the_question_names_each_point_and_is_put_once(self) -> None:
        asked = self._end_turn("hold", *READ_ONLY_BLOCKERS)

        for finding in READ_ONLY_BLOCKERS:
            assert str(finding["summary"]) in asked
        assert "`reproduction`" in asked
        assert "merge_safe" in asked
        assert self._end_turn("hold", *READ_ONLY_BLOCKERS) == ""

    def test_a_hold_with_a_blocker_that_was_run_is_not_asked(self) -> None:
        assert self._end_turn("hold", SHOWN_IN_CODE, *READ_ONLY_BLOCKERS) == ""

    def test_a_hold_on_red_checks_a_pass_and_a_hold_on_an_optional_point_are_not_asked(self) -> None:
        assert self._end_turn("hold", *READ_ONLY_BLOCKERS, checks="failed") == ""
        assert self._end_turn("merge_safe", *READ_ONLY_BLOCKERS) == ""
        assert self._end_turn("hold", OPTIONAL_WORDING) == ""


class TestTheCodingResultIsHeldToItsAnswers(TestCase):
    def test_a_round_that_answers_nothing_it_was_asked_to_check_is_sent_back(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", role=Ticket.Role.AUTHOR, state=Ticket.State.TESTED)
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, agent_id="code"),
            phase="coding",
            execution_reason="Code review HOLD.\nCheck first: true?\n- C1 [note] src/a.py:3 — the retry never stops",
        )
        task.claim(claimed_by="worker")
        modified = [{"path": "src/a.py", "action": "modified"}]

        attempt = record_result_envelope(task, {"summary": "fixed", "files_modified": modified}, phase="coding")

        assert attempt.error.startswith("missing required evidence")
        assert "C1" in attempt.error
