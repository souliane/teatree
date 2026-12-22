"""A gate-exception card says which command, for which merge request, why, and what Approve does."""

import dataclasses

from django.test import TestCase

from teatree.core.gates.gate_escape_request import request_owner_escape
from teatree.core.models import PullRequest, Ticket
from teatree.core.models.gate_escape import EscapeScope
from teatree.core.owner_question_message import render_blocks, render_text

MERGE_REQUEST = "https://gitlab.com/acme/widget/-/merge_requests/12"
REASON = (
    f"Merge widget merge request 12 (drop the spare slot, {MERGE_REQUEST}) and defer its two open acceptance "
    "items as next work. Your earlier yes named the question, not this ticket, so one more tap is needed. "
    "The rubric item stays visible on the ticket for the next round of review and nothing else is waived."
)
COMMAND = "t3 teatree ticket rubric-waive 11 --text-hash 0123456789abcdef0123456789abcdef --reason 'graded fail'"


def _scope(reason: str = REASON) -> EscapeScope:
    return EscapeScope(
        gate="gate_bypass",
        reason=reason,
        actor="coding-agent",
        subject="/work/widget",
        head="",
        action_digest="b" * 64,
        session_id="session-1",
        call_id="call-1",
        excerpt=COMMAND,
    )


class TestGateExceptionCardContext(TestCase):
    def setUp(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", short_description="Drop the spare slot")
        PullRequest.objects.create(ticket=ticket, url=MERGE_REQUEST, repo="acme/widget", iid="12")

    def test_the_card_names_the_command_the_merge_request_and_the_full_reason(self) -> None:
        assert len(REASON) > 300
        assert REASON.count(". ") >= 2

        row = request_owner_escape(_scope())
        text = render_text(row)
        lines = text.splitlines()

        assert lines[1] == f"<{MERGE_REQUEST}|Drop the spare slot>"
        assert lines[2].startswith("Command: `t3 teatree ticket rubric-waive 11 --text-hash")
        assert f"> {REASON}" in text
        assert "*Approve* (recommended): Lets this one command run once." in text
        assert "The agent reported a false block." not in text
        assert f"> {REASON}" in " ".join(block.get("text", {}).get("text", "") for block in render_blocks(row))

    def test_a_long_command_is_shown_whole_and_a_long_reason_is_never_replaced(self) -> None:
        long_reason = " ".join(["The agent explains why this one command must run."] * 12)

        row = request_owner_escape(dataclasses.replace(_scope(long_reason), excerpt=f"{COMMAND} {COMMAND}"))
        text = render_text(row)

        assert f"> {long_reason}" in text
        command_line = next(line for line in text.splitlines() if line.startswith("Command: "))
        assert command_line == f"Command: `{COMMAND} {COMMAND}`"
