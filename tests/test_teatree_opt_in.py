"""Tests for teatree opt-in: marker mechanism, gated injection points.

Covers must-fire / must-NOT-fire directions for:
1. Fresh session (no marker) -- injection points silent.
2. Marker present -- injection points fire as before.
3. handle_track_skill_usage sets marker for t3:interactive and for skills that
    require: [interactive] (closure expansion).
"""

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from hooks.scripts import engagement, skill_usage_tracking, state_files
from hooks.scripts.loop_registry_path import read_loop_registry
from hooks.scripts.session_opt_in import opted_in
from hooks.scripts.session_start_bootstrap import handle_session_start_bootstrap
from hooks.scripts.skill_usage_tracking import handle_track_skill_usage
from tests._test_home import home_under

# ── Fixtures ──────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(state_files, "STATE_DIR", state)
    monkeypatch.setenv("FACTORY_CLAUDE_STATUSLINE_STATE_DIR", str(state))

    reg_dir = tmp_path / "data"
    reg_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("T3_LOOP_REGISTRY_DIR", str(reg_dir))

    # A headless factory agent runs this suite with the Agent-SDK lane exported
    # (``session_lane``) — an unpinned env would decide the delivery assertions
    # below rather than the gating under test.
    monkeypatch.delenv("CLAUDE_AGENT_SDK_VERSION", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    clean_home = home_under(tmp_path)
    monkeypatch.setenv("HOME", str(clean_home))


def _mark_active(session_id: str) -> None:
    (state_files.STATE_DIR / f"{session_id}.teatree-active").touch()


def _is_marked_active(session_id: str) -> bool:
    return (state_files.STATE_DIR / f"{session_id}.teatree-active").is_file()


def _resolve_closure_as(monkeypatch: pytest.MonkeyPatch, closure: Callable[[list[str]], list[str]]) -> None:
    """Both readers of a skill's ``requires:`` closure: the one that records it and the one that opts in."""
    for reader in (skill_usage_tracking, engagement):
        monkeypatch.setattr(reader, "resolve_skill_closure", closure)


def _live_pid() -> int:
    return os.getpid()


# ── opted_in ──────────────────────────────────────────────────────────


class TestOptedIn:
    def test_returns_false_when_no_marker(self) -> None:
        assert opted_in("fresh-session") is False

    def test_returns_false_for_empty_session_id(self) -> None:
        assert opted_in("") is False

    def test_returns_true_when_marker_exists(self) -> None:
        _mark_active("active-session")
        assert opted_in("active-session") is True

    def test_different_session_is_not_active(self) -> None:
        _mark_active("session-a")
        assert opted_in("session-b") is False


# ── handle_session_start_bootstrap gating ─────────────────────────────


class TestSessionStartBootstrapGating:
    @pytest.mark.parametrize("marked", [False, True])
    def test_a_session_start_never_claims_the_loop_slot_nor_announces_one(
        self, capsys: pytest.CaptureFixture[str], *, marked: bool
    ) -> None:
        if marked:
            _mark_active("teatree-session")
        handle_session_start_bootstrap({"session_id": "teatree-session"})
        out = capsys.readouterr().out
        assert "/t3:interactive" not in out
        assert "attended loop slot" not in out
        assert read_loop_registry() == {}


class TestTrackSkillUsageSetsMarker:
    def test_teatree_skill_sets_marker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _resolve_closure_as(monkeypatch, lambda skills: skills)
        handle_track_skill_usage(
            {
                "session_id": "track-sess",
                "tool_name": "Skill",
                "tool_input": {"skill": "t3:interactive"},
            }
        )
        assert _is_marked_active("track-sess")

    def test_bare_teatree_skill_name_sets_marker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _resolve_closure_as(monkeypatch, lambda skills: skills)
        handle_track_skill_usage(
            {
                "session_id": "track-sess2",
                "tool_name": "Skill",
                "tool_input": {"skill": "interactive"},
            }
        )
        assert _is_marked_active("track-sess2")

    def test_non_teatree_skill_does_not_set_marker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _resolve_closure_as(monkeypatch, lambda skills: skills)
        handle_track_skill_usage(
            {
                "session_id": "track-sess3",
                "tool_name": "Skill",
                "tool_input": {"skill": "t3:code"},
            }
        )
        assert not _is_marked_active("track-sess3")

    def test_closure_with_teatree_sets_marker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _resolve_closure_as(monkeypatch, lambda skills: [*list(skills), "t3:interactive"])
        handle_track_skill_usage(
            {
                "session_id": "track-sess4",
                "tool_name": "Skill",
                "tool_input": {"skill": "t3:ticket"},
            }
        )
        assert _is_marked_active("track-sess4")

    def test_marker_is_idempotent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _resolve_closure_as(monkeypatch, lambda skills: skills)
        for _ in range(3):
            handle_track_skill_usage(
                {
                    "session_id": "track-sess5",
                    "tool_name": "Skill",
                    "tool_input": {"skill": "t3:interactive"},
                }
            )
        assert _is_marked_active("track-sess5")

    def test_instructions_loaded_with_teatree_sets_marker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _resolve_closure_as(monkeypatch, lambda skills: skills)
        handle_track_skill_usage(
            {
                "session_id": "track-sess6",
                "skills": [{"name": "t3:interactive"}],
            }
        )
        assert _is_marked_active("track-sess6")


# ── Real closure: cross-cutting skills must NOT drag in teatree (FINDING B) ──

_SKILLS_TREE = Path(__file__).resolve().parents[1] / "skills"
# Lifecycle skills shared with downstream overlays: loading one in an overlay
# session must NOT activate teatree's loop machinery.
_CROSS_CUTTING_SKILLS = [
    "code",
    "ticket",
    "review",
    "ship",
    "test",
    "followup",
    "handover",
    "next",
    "review-request",
    "wip",
    "dogfooding",
]


class TestRealClosureMarkerActivation:
    @pytest.fixture(autouse=True)
    def _real_skill_tree(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("T3_SKILL_SEARCH_DIRS", str(_SKILLS_TREE))

    @pytest.mark.parametrize("skill", _CROSS_CUTTING_SKILLS)
    def test_cross_cutting_skill_does_not_set_marker(self, skill: str) -> None:
        session = f"overlay-{skill}"
        handle_track_skill_usage(
            {
                "session_id": session,
                "tool_name": "Skill",
                "tool_input": {"skill": f"t3:{skill}"},
            }
        )
        assert not _is_marked_active(session)

    def test_direct_teatree_skill_sets_marker(self) -> None:
        handle_track_skill_usage(
            {
                "session_id": "tt-direct",
                "tool_name": "Skill",
                "tool_input": {"skill": "t3:interactive"},
            }
        )
        assert _is_marked_active("tt-direct")


# ── engage(): the single engagement seam (redesign §8.1) ──────────────


class TestEngageIsTheSingleSeam:
    """Every engagement path writes ``.teatree-active`` through one routine."""

    def test_engage_marks_active(self) -> None:
        engagement.engage("eng-sess")
        assert _is_marked_active("eng-sess")

    def test_engage_creates_state_dir(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        missing = tmp_path / "not-yet"
        monkeypatch.setattr(state_files, "STATE_DIR", missing)
        engagement.engage("dir-sess")
        assert (missing / "dir-sess.teatree-active").is_file()

    def test_engage_empty_session_is_noop(self) -> None:
        engagement.engage("")
        assert not any(state_files.STATE_DIR.glob("*.teatree-active"))

    def test_engage_is_idempotent(self) -> None:
        engagement.engage("idem-sess")
        engagement.engage("idem-sess")
        assert _is_marked_active("idem-sess")

    def test_skill_load_engages_through_the_seam(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _resolve_closure_as(monkeypatch, lambda skills: skills)
        seen: list[str] = []
        monkeypatch.setattr(skill_usage_tracking, "engage", seen.append)
        handle_track_skill_usage(
            {
                "session_id": "skill-sess",
                "tool_name": "Skill",
                "tool_input": {"skill": "t3:interactive"},
            }
        )
        assert seen == ["skill-sess"]


# ── Statusline shell script gating ────────────────────────────────────

_BASH = shutil.which("bash") or "/bin/bash"


class TestStatuslineGating:
    def _run_statusline(
        self,
        session_id: str,
        state_dir: Path,
        *,
        home: Path | None = None,
        extra_env: dict | None = None,
    ) -> str:
        script = Path(__file__).resolve().parents[1] / "hooks" / "scripts" / "statusline.sh"
        payload = json.dumps({"session_id": session_id})
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(home) if home is not None else os.environ.get("HOME", ""),
            "FACTORY_CLAUDE_STATUSLINE_STATE_DIR": str(state_dir),
            "FACTORY_STATUSLINE_FILE": str(state_dir / "statusline.txt"),
        }
        if extra_env:
            env.update(extra_env)
        result = subprocess.run(
            [_BASH, str(script)],
            input=payload,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        return result.stdout

    def test_an_opted_in_session_renders_the_full_bar(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "teatree-sess.teatree-active").touch()
        (state_dir / "statusline.txt").write_text("full-bar-marker\n", encoding="utf-8")
        out = self._run_statusline("teatree-sess", state_dir, home=tmp_path / "fresh-home")
        assert "full-bar-marker" in out

    def test_a_session_that_never_opted_in_sees_only_the_hint(self, tmp_path: Path) -> None:
        state_dir = tmp_path / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "statusline.txt").write_text("full-bar-marker\n", encoding="utf-8")
        out = self._run_statusline("no-teatree-sess", state_dir, home=tmp_path / "fresh-home")
        assert "full-bar-marker" not in out
        assert "/t3:interactive" in out


class TestLifecycleSkillEngagesNothing:
    """A plain ``t3:`` lifecycle skill writes no engagement marker; only ``/t3:interactive`` opts in."""

    @pytest.fixture(autouse=True)
    def _identity_closure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _resolve_closure_as(monkeypatch, lambda skills: skills)

    @pytest.mark.parametrize(
        "loaded",
        [
            {"tool_name": "Skill", "tool_input": {"skill": "t3:code"}},
            {"skills": [{"name": "t3:review"}]},
        ],
    )
    def test_a_lifecycle_skill_leaves_the_session_unengaged(self, loaded: dict) -> None:
        handle_track_skill_usage({"session_id": "o1", **loaded})
        assert sorted(p.name for p in state_files.STATE_DIR.glob("o1.*")) == ["o1.skills"]
        assert opted_in("o1") is False


class TestExplicitTeatreeEngages:
    """Explicitly loading ``/t3:interactive`` while OFF sets the marker and engages."""

    @pytest.fixture(autouse=True)
    def _identity_closure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _resolve_closure_as(monkeypatch, lambda skills: skills)

    def test_teatree_skill_engages_session(self) -> None:
        assert opted_in("tt-explicit") is False
        handle_track_skill_usage(
            {"session_id": "tt-explicit", "tool_name": "Skill", "tool_input": {"skill": "t3:interactive"}}
        )
        assert _is_marked_active("tt-explicit")
        assert opted_in("tt-explicit") is True
