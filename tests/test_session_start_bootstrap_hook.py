"""Tests for the SessionStart hook handler.

The handler merges what a starting session needs into one ``additionalContext`` write: the
snapshot a compaction left, a parked hand-off, and the advisories.

Module note — why every ``teatree.*`` import here sits inside its test body: this
module lives at the ``tests/`` ROOT because it exercises a hook, not one ``src``
package, so a top-level ``teatree.<pkg>`` import makes it mis-pathed under the
test-path-mirror gate (``tests/teatree_quality/test_test_path_mirror.py``).
"""

import json

import pytest

import hooks.scripts.hook_router as router
from hooks.scripts.session_start_bootstrap import handle_session_start_bootstrap


class TestSessionStartWiredIntoRouter:
    def test_session_start_in_handlers_table(self) -> None:
        assert handle_session_start_bootstrap in router._HANDLERS["SessionStart"]

    def test_no_session_id_produces_no_output(self, capsys: pytest.CaptureFixture[str]) -> None:
        handle_session_start_bootstrap({})
        assert capsys.readouterr().out == ""


class TestAutocompactAdvisoryIntegration:
    """Pin that the SessionStart handler surfaces the advisory.

    The advisory covers an auto-compact percentage without a window on
    1M-capable models (see
    ``teatree.core.autocompact_advisory``). When the env-var combo
    matches the trip condition, the SessionStart handler must append
    the advisory text to ``additionalContext`` so the agent can read
    it the moment the session starts.
    """

    def test_advisory_appended_when_the_percentage_has_no_effect(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        monkeypatch.setenv("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", "25")
        monkeypatch.delenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", raising=False)
        monkeypatch.delenv("DISABLE_COMPACT", raising=False)
        monkeypatch.delenv("DISABLE_AUTO_COMPACT", raising=False)
        monkeypatch.setenv("CLAUDE_CODE_MODEL", "claude-opus-4-7[1m]")

        handle_session_start_bootstrap({"session_id": "s1", "agent_id": "a1"})

        payload = json.loads(capsys.readouterr().out)
        context = payload["hookSpecificOutput"]["additionalContext"]
        assert "AUTO-COMPACT PERCENTAGE HAS NO EFFECT" in context
        assert "CLAUDE_CODE_AUTO_COMPACT_WINDOW" in context
        assert "1000000" in context

    def test_no_advisory_when_window_already_set(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        # User already has the fix env var in place — must NOT nag.
        monkeypatch.setenv("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", "25")
        monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "1000000")
        monkeypatch.setenv("CLAUDE_CODE_MODEL", "claude-opus-4-7[1m]")

        handle_session_start_bootstrap({"session_id": "s2", "agent_id": "a2"})

        assert "AUTO-COMPACT PERCENTAGE HAS NO EFFECT" not in capsys.readouterr().out

    def test_no_advisory_when_pct_override_unset(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        # No user-expressed threshold → no advisory.
        monkeypatch.delenv("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", raising=False)
        monkeypatch.setenv("CLAUDE_CODE_MODEL", "claude-opus-4-7[1m]")

        handle_session_start_bootstrap({"session_id": "s3", "agent_id": "a3"})

        assert "AUTO-COMPACT PERCENTAGE HAS NO EFFECT" not in capsys.readouterr().out
