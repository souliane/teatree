"""Whether a failed run's reason says its conversation ran out, read where the runner stamps it."""

import pytest

from teatree.agents.runner_failure_taxonomy import missing_conversation_reason
from teatree.core.modelkit.conversation_end import exhausted_the_conversation, lost_conversation_id
from teatree.core.modelkit.task_failure_taxonomy import (
    COMPACTION_BLOCKED_MARKER,
    CONTEXT_EXHAUSTED_MARKER,
    RESULT_ERROR_MARKER,
)


class TestOnlyAStampedExhaustionSendsTheRetryFresh:
    """The exhaustion markers are read where the runner stamps them, never anywhere in the text.

    ``exhausted_the_conversation`` decides whether a retry drops its resume. Matching a marker
    loose in the detail hands that verdict to any transient failure whose CLI output happens to
    quote one — a test name, a grep line — and the retry loses a conversation it should keep.
    """

    _COMPACTION = (
        f"{RESULT_ERROR_MARKER} {COMPACTION_BLOCKED_MARKER}Claude Code tried to auto-compact the run's "
        "history; the compaction was blocked and the run ended so it re-dispatches as a fresh session"
    )
    _CONTEXT_FULL = f"{RESULT_ERROR_MARKER} {CONTEXT_EXHAUSTED_MARKER} — subtype=error — prompt is too long"

    @pytest.mark.parametrize("reason", [_COMPACTION, _CONTEXT_FULL])
    def test_a_stamped_exhaustion_sends_the_retry_fresh(self, reason: str) -> None:
        assert exhausted_the_conversation(reason) is True

    @pytest.mark.parametrize(
        "detail",
        [
            f"pytest failed — tests/teatree_agents/test_compaction_guard.py::test_{CONTEXT_EXHAUSTED_MARKER}",
            f"grep -rn '{COMPACTION_BLOCKED_MARKER}' src/ exited 1",
        ],
    )
    def test_a_transient_failure_that_merely_quotes_a_marker_keeps_its_conversation(self, detail: str) -> None:
        assert exhausted_the_conversation(f"{RESULT_ERROR_MARKER} subtype=error — {detail}") is False

    def test_a_reason_the_runner_never_stamped_keeps_its_conversation(self) -> None:
        """No ``result_error:`` prefix means no run-ending result — whatever the text quotes."""
        assert exhausted_the_conversation(f"harness_crash: {CONTEXT_EXHAUSTED_MARKER} in the traceback") is False

    def test_a_blank_reason_keeps_its_conversation(self) -> None:
        assert exhausted_the_conversation("") is False


class TestOnlyASessionIdIsReadOffAGoneConversation:
    _SESSION = "0a1c89a0-58d4-4c1e-9a43-2f7e1b6c9d10"

    def test_the_session_a_refused_resume_names_is_the_one_lost(self) -> None:
        assert lost_conversation_id(missing_conversation_reason(self._SESSION)) == self._SESSION

    def test_a_token_that_is_no_session_id_names_no_lost_session(self) -> None:
        assert lost_conversation_id(missing_conversation_reason("not_a_session")) == ""
