"""Tests for post-compaction snapshot recovery.

The harness fires ``PostCompact``, but in the Claude Code hook response
schema ``PostCompact`` has **no**
``hookSpecificOutput`` entry — it cannot inject ``additionalContext``. The
only post-compaction event whose output the harness reads is
``SessionStart`` with ``source == "compact"``. Recovery therefore happens
in the SessionStart bootstrap handler; the snapshot itself is written,
agent-action-free, by the ``PreCompact`` handler. These tests drive the
realistic event sequence (PreCompact write -> SessionStart/compact
recover) rather than calling a handler whose output the harness discards.
"""

import json
from pathlib import Path

import pytest

import hooks.scripts.hook_router as router
from hooks.scripts import session_start_bootstrap, state_files
from hooks.scripts.precompact_snapshot import T3_TEMP_PREFIX, handle_pre_compact
from hooks.scripts.session_start_bootstrap import (
    _find_temp_files,
    _recover_snapshot_context,
    handle_session_start_bootstrap,
)
from tests._unreadable_file import skip_if_root


@pytest.fixture(autouse=True)
def _isolate_filesystem(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point STATE_DIR/_TMP_DIR and the loop registry at temp dirs."""
    original_state, original_tmp = state_files.STATE_DIR, session_start_bootstrap._TMP_DIR
    state_files.STATE_DIR = tmp_path / "state"
    session_start_bootstrap._TMP_DIR = tmp_path / "tmp"
    state_files.STATE_DIR.mkdir(parents=True, exist_ok=True)
    session_start_bootstrap._TMP_DIR.mkdir(parents=True, exist_ok=True)
    reg_dir = tmp_path / "data"
    reg_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("T3_LOOP_REGISTRY_DIR", str(reg_dir))
    yield
    state_files.STATE_DIR = original_state
    session_start_bootstrap._TMP_DIR = original_tmp


class TestFindTempFiles:
    def test_no_files_returns_empty(self) -> None:
        assert _find_temp_files("sess-123") == []

    def test_finds_session_specific_file_in_state_dir(self) -> None:
        f = state_files.STATE_DIR / f"{T3_TEMP_PREFIX}sess-123-20260403-1200.md"
        f.write_text("findings", encoding="utf-8")

        result = _find_temp_files("sess-123")
        assert len(result) == 1
        assert result[0].name == f.name

    def test_finds_legacy_files_in_tmp(self) -> None:
        f = session_start_bootstrap._TMP_DIR / f"{T3_TEMP_PREFIX}other-session-20260403-1200.md"
        f.write_text("old findings", encoding="utf-8")

        result = _find_temp_files("sess-123")
        assert len(result) == 1
        assert result[0].name == f.name


class TestRecoverSnapshotContext:
    """Direct coverage of the recovery-context builder's edge branches."""

    def test_no_files_returns_none(self) -> None:
        assert _recover_snapshot_context("no-such-session") is None

    @skip_if_root
    def test_unreadable_file_is_skipped(self) -> None:
        session_id = "perm-denied"
        f = state_files.STATE_DIR / f"{T3_TEMP_PREFIX}{session_id}-20260403-1200.md"
        f.write_text("unreadable", encoding="utf-8")
        f.chmod(0o000)
        try:
            # The only snapshot is unreadable -> nothing recoverable.
            assert _recover_snapshot_context(session_id) is None
        finally:
            f.chmod(0o644)


class TestPreCompactWritesSnapshotWithoutAgentAction:
    """The fail-safe: PreCompact persists durable state with zero agent action."""

    def test_precompact_writes_snapshot_file_from_durable_state(self) -> None:
        session_id = "auto-sess"
        (state_files.STATE_DIR / f"{session_id}.active").write_text("/repo/a\n", encoding="utf-8")

        handle_pre_compact({"session_id": session_id})

        snap = state_files.STATE_DIR / f"{T3_TEMP_PREFIX}{session_id}-precompact.md"
        assert snap.is_file()
        assert "/repo/a" in snap.read_text(encoding="utf-8")


class TestSessionStartCompactRecoversSnapshot:
    """Recovery on the only post-compaction event the harness reads."""

    def test_source_compact_reinjects_precompact_snapshot(self, capsys: pytest.CaptureFixture[str]) -> None:
        session_id = "round-trip-sess"
        (state_files.STATE_DIR / f"{session_id}.active").write_text("/repo/work\n", encoding="utf-8")

        handle_pre_compact({"session_id": session_id})
        capsys.readouterr()  # discard PreCompact's own stdout

        handle_session_start_bootstrap({"session_id": session_id, "source": "compact"})

        out = capsys.readouterr().out
        # Exactly one JSON object on stdout (chained writes would be invalid).
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        assert "PRE-COMPACTION SNAPSHOTS RECOVERED" in ctx
        assert "/repo/work" in ctx

    def test_recovers_arbitrary_snapshot_content(self, capsys: pytest.CaptureFixture[str]) -> None:
        session_id = "sess-456"
        f = state_files.STATE_DIR / f"{T3_TEMP_PREFIX}{session_id}-20260403-1200.md"
        f.write_text("# Retro Findings\n\n- Learned X\n- Fixed Y", encoding="utf-8")

        handle_session_start_bootstrap({"session_id": session_id, "source": "compact"})

        ctx = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
        assert "Learned X" in ctx
        assert "Fixed Y" in ctx
        assert "PRE-COMPACTION SNAPSHOTS RECOVERED" in ctx

    def test_multiple_snapshots_are_joined(self, capsys: pytest.CaptureFixture[str]) -> None:
        session_id = "sess-multi"
        for i, content in enumerate(["Finding A", "Finding B"]):
            f = state_files.STATE_DIR / f"{T3_TEMP_PREFIX}{session_id}-20260403-120{i}.md"
            f.write_text(content, encoding="utf-8")

        handle_session_start_bootstrap({"session_id": session_id, "source": "compact"})

        ctx = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
        assert "Finding A" in ctx
        assert "Finding B" in ctx

    def test_empty_snapshot_is_not_injected(self, capsys: pytest.CaptureFixture[str]) -> None:
        session_id = "sess-empty"
        f = state_files.STATE_DIR / f"{T3_TEMP_PREFIX}{session_id}-20260403-1200.md"
        f.write_text("", encoding="utf-8")

        handle_session_start_bootstrap({"session_id": session_id, "source": "compact"})

        assert "PRE-COMPACTION SNAPSHOTS RECOVERED" not in capsys.readouterr().out

    def test_non_compact_source_does_not_inject_recovery(self, capsys: pytest.CaptureFixture[str]) -> None:
        session_id = "sess-startup"
        f = state_files.STATE_DIR / f"{T3_TEMP_PREFIX}{session_id}-20260403-1200.md"
        f.write_text("stale snapshot", encoding="utf-8")

        handle_session_start_bootstrap({"session_id": session_id, "source": "startup"})

        out = capsys.readouterr().out
        assert "PRE-COMPACTION SNAPSHOTS RECOVERED" not in out
        assert "stale snapshot" not in out

    def test_missing_source_field_defaults_to_no_recovery(self, capsys: pytest.CaptureFixture[str]) -> None:
        session_id = "sess-nosrc"
        f = state_files.STATE_DIR / f"{T3_TEMP_PREFIX}{session_id}-20260403-1200.md"
        f.write_text("stale snapshot", encoding="utf-8")

        handle_session_start_bootstrap({"session_id": session_id})

        assert "PRE-COMPACTION SNAPSHOTS RECOVERED" not in capsys.readouterr().out


class TestPostCompactHookIsNotRegistered:
    """The harness discards PostCompact output (no hookSpecificOutput entry)."""

    def test_postcompact_not_in_handler_table(self) -> None:
        assert "PostCompact" not in router._HANDLERS
