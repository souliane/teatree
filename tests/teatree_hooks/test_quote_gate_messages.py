"""The quote gate's operator-facing reasons — one renderer, one row per surface.

The arm's placement detail is ridden by the never-lockout contract, the
liveness corpus and the deny-circuit leak family, so it is pinned against its literal.
The arm is the one corrected: it used to borrow the dispatch arm's sentence
and tell the operator their task-list ENTRY was a prompt a sub-agent would echo.
"""

import pytest

from teatree.hooks import quote_gate_messages as messages
from teatree.hooks.quote_scanner import HIGH, MEDIUM, Finding, ScanResult


def _high() -> ScanResult:
    return ScanResult(findings=[Finding(name="heading-user-mandate", severity=HIGH, excerpt="x")])


class TestThePublishArm:
    def test_block_message_lists_matched_pattern_names(self) -> None:
        message = messages.format_block_message(_high())
        assert "heading-user-mandate" in message
        assert "rephrase without the quoted span or ask the owner" in message.lower()
        assert "Ask the owner to review the blocked publication" in message
        assert "QUOTE_OK" not in message
        assert "--quote-ok" not in message
        assert "re-issue" not in message
        assert "set QUOTE_OK=1" not in message

    def test_slack_mcp_block_names_quoted_owner_text_and_owner_approval(self) -> None:
        message = messages.format_block_message(_high(), slack_mcp=True)
        assert "The scan matched quoted owner text" in message
        assert "rephrase without the quoted span or ask the owner" in message.lower()
        assert "Ask the owner to review the blocked publication" in message
        assert "re-issue" not in message
        assert "set QUOTE_OK=1" not in message

    def test_warn_message_lists_matched_pattern_names(self) -> None:
        result = ScanResult(findings=[Finding(name="per-user-direction", severity=MEDIUM, excerpt="x")])
        assert "per-user-direction" in messages.format_warn_message(result)


class TestEachArmDescribesItsOwnSurface:
    def test_the_dispatch_arm_names_the_privacy_boundary(self) -> None:
        message = messages.format_dispatch_block_message(_high())
        assert "pre-dispatch quote-scanner" in message
        assert "Agent/Task prompt" in message
        assert "does not accept an inline escape" in message
        assert "quote-ok" not in message

    def test_the_task_entry_arm_names_the_carrier_it_actually_scans(self) -> None:
        message = messages.format_task_entry_warning_message(_high())
        assert "task subject/description" in message
        assert "heading-user-mandate" in message
        assert "Paraphrase the existing task with TaskUpdate." in message
        assert "quote-ok" not in message

    @pytest.mark.parametrize("retired", ["pre-dispatch", "Agent/Task prompt", "before dispatching", "sub-agent"])
    def test_the_task_entry_arm_asserts_no_dispatch_premise(self, retired: str) -> None:
        # The event has ONE producer, the TaskCreate tool, so this arm never sees a
        # dispatch — a reason claiming otherwise sends the reader to the wrong remedy.
        assert retired not in messages.format_task_entry_warning_message(_high())

    def test_a_high_match_with_no_excerpt_drops_the_example_clause(self) -> None:
        result = ScanResult(findings=[Finding(name="heading-user-mandate", severity=HIGH, excerpt="")])
        assert "(e.g." not in messages.format_task_entry_warning_message(result)


class TestTheSurfacesAreDistinct:
    def test_no_two_surfaces_share_a_clause_set(self) -> None:
        # A surface added as a copy of another is the shape this table exists to stop.
        surfaces = [messages.DISPATCH_SURFACE, messages.TASK_ENTRY_SURFACE]
        assert len({tuple(vars(s).values()) for s in surfaces}) == len(surfaces)
