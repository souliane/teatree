# test-path: cross-cutting — drives hooks/scripts/hook_router.py + subagent_hint.py; no src/teatree/ mirror.
"""A sub-agent deny must not advertise a self-authorize escape hatch.

A deny that offers the owner a per-call
``[quote-ok: <reason>]`` approval is rewritten at the ``emit_pretooluse_deny``
chokepoint when a sub-agent receives it; a sub-agent cannot self-authorize a bypass.
"""

from pathlib import Path

import pytest

from hooks.scripts import hook_context, state_files, subagent_hint
from teatree.hooks.quote_gate_messages import format_dispatch_block_message
from teatree.hooks.quote_scanner import HIGH, Finding, ScanResult


@pytest.fixture(autouse=True)
def _breaker_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Isolate the deny-streak state and pin the per-process hook context so the
    # emit chokepoint can read the (main-vs-sub) agent origin.
    monkeypatch.setattr(state_files, "STATE_DIR", tmp_path / "state")
    state_files.STATE_DIR.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(hook_context, "CURRENT_EVENT", "PreToolUse")


class TestSuppressHelperUnit:
    """Direct unit coverage of the rewrite predicate, over the hint the gates emit today."""

    _HINTED = format_dispatch_block_message(ScanResult([Finding("owner-quote", HIGH, "you said")]))

    def test_main_agent_unchanged(self) -> None:
        assert subagent_hint.suppress_self_auth_hint_for_subagent(self._HINTED, {}) == self._HINTED

    def test_a_never_escapable_gate_message_is_left_untouched_for_a_subagent(self) -> None:
        out = subagent_hint.suppress_self_auth_hint_for_subagent(
            self._HINTED, {"agent_id": "a-1"}, "dispatch_quote_scanner"
        )
        assert out == self._HINTED

    def test_human_only_hint_is_rewritten_for_subagent(self) -> None:
        reason = "BLOCKED: raw review post. Use `[gate-escape:raw_review_post: <reason>]` after owner approval."
        out = subagent_hint.suppress_self_auth_hint_for_subagent(reason, {"agent_id": "a-1"}, "raw_review_post")
        assert "[gate-escape:" not in out
        assert "cannot grant an owner-only exception" in out
        assert out.startswith("BLOCKED: raw review post.")

    def test_audited_hint_remains_available_to_subagent(self) -> None:
        reason = "BLOCKED: use `[gate-escape:git_add_all: <reason>]`."
        assert subagent_hint.suppress_self_auth_hint_for_subagent(reason, {"agent_id": "a-1"}, "git_add_all") == reason

    def test_a_retired_variable_form_is_not_matched(self) -> None:
        reason = (
            "BLOCKED: some gate. Rephrase without the quoted span or ask the owner. "
            "The owner may approve this one post with a per-call QUOTE_OK=1 override (it is recorded)."
        )

        assert subagent_hint.suppress_self_auth_hint_for_subagent(reason, {"agent_id": "a-1"}) == reason

    def test_subagent_reason_without_hint_is_untouched(self) -> None:
        plain = "BLOCKED: out-of-band merge on a managed repo."
        assert subagent_hint.suppress_self_auth_hint_for_subagent(plain, {"agent_id": "a-1"}) == plain
