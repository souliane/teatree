"""Tests for the PreCompact auto-snapshot hook.

A background sub-agent that auto-compacts WITHOUT having run /t3:retro must
still recover its identity and assignment after compaction. The PreCompact
hook must therefore write a deterministic snapshot from DURABLE state alone
(loop registry, per-session active-repos / loaded-skills) — no dependence on
the agent having behaviorally written a snapshot first. Recovery happens on
the only post-compaction event the harness reads: SessionStart
with ``source == "compact"``.
"""

import json
import os
from pathlib import Path

import pytest

from hooks.scripts import session_start_bootstrap, state_files
from hooks.scripts.loop_registry_path import OWNER_LOOP
from hooks.scripts.precompact_snapshot import T3_TEMP_PREFIX, handle_pre_compact
from hooks.scripts.session_start_bootstrap import handle_session_start_bootstrap
from tests._loop_registry import write_loop_registry


@pytest.fixture(autouse=True)
def _isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point STATE_DIR, _TMP_DIR and the loop registry at temp dirs."""
    state_files.STATE_DIR = tmp_path / "state"
    session_start_bootstrap._TMP_DIR = tmp_path / "tmp"
    state_files.STATE_DIR.mkdir(parents=True, exist_ok=True)
    session_start_bootstrap._TMP_DIR.mkdir(parents=True, exist_ok=True)
    reg_dir = tmp_path / "data"
    reg_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("T3_LOOP_REGISTRY_DIR", str(reg_dir))


def _snapshot_for(session_id: str) -> Path:
    return state_files.STATE_DIR / f"{T3_TEMP_PREFIX}{session_id}-precompact.md"


class TestPreCompactSnapshotFromDurableState:
    def test_subagent_session_gets_snapshot_from_loop_registry(self) -> None:
        session_id = "subagent-loop-sess"
        write_loop_registry(
            {
                OWNER_LOOP: {
                    "session_id": session_id,
                    "agent_id": "agent-abc-123",
                    "pid": os.getppid(),
                    "heartbeat_ts": 1,
                }
            }
        )

        handle_pre_compact({"session_id": session_id})

        snapshot = _snapshot_for(session_id)
        assert snapshot.is_file()
        body = snapshot.read_text(encoding="utf-8")
        assert "agent-abc-123" in body
        # Slot-owner snapshot — no roster name, no spawn brief, nothing to re-arm.
        assert "holds the host's attended loop slot" in body
        assert "loops tick" not in body
        assert "claim-next" not in body

    def test_snapshot_does_not_consume_spawn_brief(self) -> None:
        """Regression: the snapshot must NOT read/emit spawn_brief.

        The tick-owner record has no brief; the old PreCompact branch
        emitted ``- Brief: …`` and was permanently-dead post-WS3. Even if
        a stale brief somehow lingers in a record, the snapshot must
        ignore it (no roster vocabulary, no ``Brief:`` line). RED before
        the dead-branch removal (it surfaced the brief); GREEN after.
        """
        session_id = "stale-brief-sess"
        write_loop_registry(
            {
                OWNER_LOOP: {
                    "session_id": session_id,
                    "agent_id": "agent-x",
                    "pid": os.getppid(),
                    "heartbeat_ts": 1,
                    "spawn_brief": "STALE-BRIEF-SENTINEL should never appear",
                }
            }
        )

        handle_pre_compact({"session_id": session_id})

        body = _snapshot_for(session_id).read_text(encoding="utf-8")
        assert "STALE-BRIEF-SENTINEL" not in body
        assert "Brief:" not in body
        assert "singletons" not in body  # retired vocabulary

    def test_snapshot_includes_active_repos_and_skills(self) -> None:
        session_id = "subagent-ctx-sess"
        write_loop_registry(
            {
                OWNER_LOOP: {
                    "session_id": session_id,
                    "agent_id": "rev-1",
                    "pid": os.getppid(),
                    "heartbeat_ts": 1,
                }
            }
        )
        (state_files.STATE_DIR / f"{session_id}.active").write_text("souliane/teatree\n", encoding="utf-8")
        (state_files.STATE_DIR / f"{session_id}.skills").write_text("t3:code\nt3:review\n", encoding="utf-8")

        handle_pre_compact({"session_id": session_id})

        body = _snapshot_for(session_id).read_text(encoding="utf-8")
        assert "souliane/teatree" in body
        assert "t3:code" in body
        assert "t3:review" in body

    def test_snapshot_written_without_agent_having_run_retro(self) -> None:
        """No prior t3-snapshot file exists — the hook must create one itself."""
        session_id = "no-retro-sess"
        write_loop_registry(
            {
                OWNER_LOOP: {
                    "session_id": session_id,
                    "agent_id": "bh-9",
                    "pid": os.getppid(),
                    "heartbeat_ts": 1,
                }
            }
        )
        assert not any(state_files.STATE_DIR.glob(f"{T3_TEMP_PREFIX}*.md"))

        handle_pre_compact({"session_id": session_id})

        assert _snapshot_for(session_id).is_file()

    def test_no_session_id_writes_nothing(self) -> None:
        handle_pre_compact({"session_id": ""})
        assert not any(state_files.STATE_DIR.glob(f"{T3_TEMP_PREFIX}*.md"))

    def test_session_not_in_registry_still_snapshots_session_id(self) -> None:
        session_id = "lone-subagent"
        (state_files.STATE_DIR / f"{session_id}.active").write_text("souliane/teatree\n", encoding="utf-8")

        handle_pre_compact({"session_id": session_id})

        snapshot = _snapshot_for(session_id)
        assert snapshot.is_file()
        assert session_id in snapshot.read_text(encoding="utf-8")


class TestSessionStartUsesHookSpecificOutputEnvelope:
    """SessionStart hook output MUST be nested under ``hookSpecificOutput``.

    The Claude Code harness silently drops the legacy flat top-level
    ``{"additionalContext": ...}`` form for SessionStart events; the
    documented schema (Agent SDK ``SessionStartHookSpecificOutput``)
    requires ``{"hookSpecificOutput": {"hookEventName": "SessionStart",
    "additionalContext": ...}}``. Empirical evidence: 24 compactions in
    session ``a1e3d2d8-…`` emitted the recovery payload via the flat form
    and zero of them resulted in the snapshot text reaching the model.
    """

    def test_compact_recovery_emits_nested_envelope(self, capsys: pytest.CaptureFixture[str]) -> None:
        session_id = "envelope-compact"
        write_loop_registry(
            {
                OWNER_LOOP: {
                    "session_id": session_id,
                    "agent_id": "agent-env-1",
                    "pid": os.getppid(),
                    "heartbeat_ts": 1,
                }
            }
        )

        handle_pre_compact({"session_id": session_id})
        capsys.readouterr()
        handle_session_start_bootstrap({"session_id": session_id, "source": "compact"})

        output = json.loads(capsys.readouterr().out)
        assert "additionalContext" not in output, "flat top-level form is silently dropped by the harness"
        assert "hookSpecificOutput" in output
        hook_specific = output["hookSpecificOutput"]
        assert hook_specific["hookEventName"] == "SessionStart"
        assert "additionalContext" in hook_specific

    def test_non_compact_session_start_also_uses_nested_envelope(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Same schema applies to the regular SessionStart path, not just source=compact."""
        monkeypatch.setenv("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", "25")
        monkeypatch.delenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", raising=False)
        monkeypatch.setenv("CLAUDE_CODE_MODEL", "claude-opus-4-7[1m]")
        handle_session_start_bootstrap({"session_id": "envelope-fresh", "source": "startup"})

        output = json.loads(capsys.readouterr().out)
        assert "additionalContext" not in output
        assert output["hookSpecificOutput"]["hookEventName"] == "SessionStart"
        assert "additionalContext" in output["hookSpecificOutput"]


class TestPreCompactSessionStartRoundTrip:
    def test_sessionstart_compact_reinjects_the_precompact_snapshot_for_subagent(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        session_id = "roundtrip-subagent"
        write_loop_registry(
            {
                OWNER_LOOP: {
                    "session_id": session_id,
                    "agent_id": "xrev-7",
                    "pid": os.getppid(),
                    "heartbeat_ts": 1,
                }
            }
        )

        handle_pre_compact({"session_id": session_id})
        capsys.readouterr()  # discard PreCompact's own stdout
        handle_session_start_bootstrap({"session_id": session_id, "source": "compact"})

        output = json.loads(capsys.readouterr().out)
        # Recovery context lives under hookSpecificOutput, not at top level.
        ctx = output["hookSpecificOutput"]["additionalContext"]
        assert "xrev-7" in ctx
        assert "attended loop slot" in ctx
        assert "PRE-COMPACTION SNAPSHOTS RECOVERED" in ctx


class TestTheCompactionInstructionsStayTheOwners:
    """Claude Code appends PreCompact stdout to the summarizer's compaction instructions, so teatree writes none."""

    def test_a_lifecycle_session_adds_nothing_to_the_compaction_and_still_gets_its_snapshot(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        session_id = "main-session"
        (state_files.STATE_DIR / f"{session_id}.skills").write_text("t3:code\n", encoding="utf-8")

        handle_pre_compact({"session_id": session_id})

        assert capsys.readouterr().out == ""
        assert _snapshot_for(session_id).is_file()
