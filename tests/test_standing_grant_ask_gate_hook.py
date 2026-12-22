# test-path: cross-cutting — tests hooks/scripts/standing_grant_ask_gate.py (hooks/); no src/teatree/ mirror.
"""PreToolUse gate: never ask the owner to sign off a substrate merge a standing grant holds.

The decision core is pinned separately; this covers the hook's contract against
real recorded owner grants — the grant lookup by repo identity, the never-lockout
escapes, and the chain position that keeps a loop-driven ask out of the
``DeferredQuestion`` mirror.
"""

import json
from collections.abc import Generator, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

import hooks.scripts.hook_router as router
from hooks.scripts import owner_question_gate, standing_grant_ask_gate
from hooks.scripts.standing_grant_ask_gate import handle_block_standing_grant_ask
from teatree.core.models.deferred_question import DeferredQuestion
from tests._control_store import ControlStore
from tests._gate_escape_audit import audited_escape
from tests._substrate_grant import record_substrate_auto_merge_grant

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


OVERLAY = "t3-teatree"
SLUG = "souliane/teatree"
OWNER = "owner:standing"
_COVERED_ASK = (
    f"Do you approve merging substrate PR https://github.com/{SLUG}/pull/4892 with --human-authorize {OWNER}?"
)
_WAIVER_ASK = "Authorize the expedite waiver for substrate PR #4805 so it can merge on pending checks?"


@pytest.fixture(autouse=True)
def _gate_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from teatree.core.overlay_loader import get_all_overlays

    monkeypatch.setenv("T3_OVERLAY_NAME", "")
    overlay = get_all_overlays()[OVERLAY]
    with patch.object(type(overlay), "get_workspace_repos", return_value=[SLUG]):
        yield


@contextmanager
def _grant_on() -> Generator[None]:
    grant = record_substrate_auto_merge_grant(OVERLAY, OWNER)
    try:
        yield
    finally:
        grant.delete()


def _ask(*questions: str, session_id: str = "sess-grant-ask") -> dict:
    return {
        "session_id": session_id,
        "tool_name": "AskUserQuestion",
        "tool_input": {
            "questions": [
                {"question": q, "header": "Merge", "options": [{"label": "Yes"}, {"label": "No"}]} for q in questions
            ]
        },
    }


def _deny_reason(capsys: pytest.CaptureFixture[str]) -> str:
    output = capsys.readouterr().out.strip()
    return json.loads(output)["permissionDecisionReason"] if output else ""


class TestDenies:
    def test_a_grant_covered_ask_is_denied_naming_the_overlay_and_the_grant(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with _grant_on():
            assert handle_block_standing_grant_ask(_ask(_COVERED_ASK)) is True

        reason = _deny_reason(capsys)
        assert OVERLAY in reason
        assert f"substrate auto-merge grant, authorized by `{OWNER}`" in reason

    def test_repo_identity_beats_the_session_overlay(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("T3_OVERLAY_NAME", "t3-some-other-overlay")

        with _grant_on():
            assert handle_block_standing_grant_ask(_ask(_COVERED_ASK)) is True

    def test_a_question_naming_no_repo_uses_the_session_overlay(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("T3_OVERLAY_NAME", OVERLAY)

        with _grant_on():
            assert handle_block_standing_grant_ask(_ask("OK to land the substrate PR?")) is True


class TestAllows:
    def test_with_no_standing_grant_asking_is_correct(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert handle_block_standing_grant_ask(_ask(_COVERED_ASK)) is False

        assert _deny_reason(capsys) == ""

    def test_a_grant_for_another_overlay_is_no_grant(self) -> None:
        record_substrate_auto_merge_grant("another-overlay", OWNER)

        assert handle_block_standing_grant_ask(_ask(_COVERED_ASK)) is False

    def test_an_ask_the_grant_does_not_cover_passes(self) -> None:
        with _grant_on():
            assert handle_block_standing_grant_ask(_ask(_WAIVER_ASK)) is False

    def test_other_tools_are_out_of_scope(self) -> None:
        event = {"session_id": "s", "tool_name": "Bash", "tool_input": {"command": f"echo '{_COVERED_ASK}'"}}

        with _grant_on():
            assert handle_block_standing_grant_ask(event) is False

    def test_malformed_tool_input_passes(self) -> None:
        with _grant_on():
            assert handle_block_standing_grant_ask({"tool_name": "AskUserQuestion", "tool_input": []}) is False


class TestNeverLockout:
    def test_a_stored_false_switch_row_does_not_disable_the_gate(
        self, tmp_path: Path, control_store: ControlStore
    ) -> None:
        control_store.set_settings({"standing_grant_ask_gate_enabled": False})

        with _grant_on():
            assert handle_block_standing_grant_ask(_ask(_COVERED_ASK)) is True

    def test_an_audited_token_allows_once_recorded(self) -> None:
        question = (
            f"[gate-escape:block-standing-grant-ask: the ask quotes the grant text for a design review] {_COVERED_ASK}"
        )
        event = _ask(question)
        with _grant_on(), audited_escape(event) as requests:
            assert handle_block_standing_grant_ask(event) is False
        assert [request["gate"] for request in requests] == ["block-standing-grant-ask"]

    def test_a_retired_marker_does_not_allow(self) -> None:
        with _grant_on():
            marker = "[grant-ask-ok: the owner asked to review this one personally]"
            assert handle_block_standing_grant_ask(_ask(f"{marker} {_COVERED_ASK}")) is True

    def test_cold_env_without_the_core_fails_open(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(standing_grant_ask_gate, "_load_core", lambda: None)

        with _grant_on():
            assert handle_block_standing_grant_ask(_ask(_COVERED_ASK)) is False

    def test_an_unreadable_grant_fails_open_and_says_skipped(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(standing_grant_ask_gate, "bootstrap_teatree_django", lambda: False)

        with _grant_on():
            assert handle_block_standing_grant_ask(_ask(_COVERED_ASK)) is False

        assert "SKIPPED" in capsys.readouterr().err


class TestChainPosition:
    """A loop-driven ask is refused BEFORE the mirror would defer it to the owner's Slack."""

    def _run_pretooluse_chain(self, data: dict) -> None:
        for handler in router._HANDLERS["PreToolUse"]:
            if handler(data):
                return

    def _loop_driven(self) -> AbstractContextManager[None]:
        @contextmanager
        def _patched() -> Generator[None]:
            with (
                patch.object(owner_question_gate, "_is_live_user_turn", return_value=False),
                patch.object(owner_question_gate, "session_drives_loop", return_value=True),
            ):
                yield

        return _patched()

    def test_a_grant_covered_loop_ask_never_reaches_the_owner(self, capsys: pytest.CaptureFixture[str]) -> None:
        with _grant_on(), self._loop_driven():
            self._run_pretooluse_chain(_ask(_COVERED_ASK, session_id="sess-loop-grant"))

        assert "substrate auto-merge grant" in _deny_reason(capsys)
        assert not DeferredQuestion.objects.filter(session_id="sess-loop-grant").exists()

    def test_without_the_grant_the_same_loop_ask_is_recorded_internal(self) -> None:
        # An undecided question is internal: a loop-driven ask names no owner decision, so it never reaches the owner.
        with self._loop_driven():
            self._run_pretooluse_chain(_ask(_COVERED_ASK, session_id="sess-loop-nogrant"))

        assert DeferredQuestion.objects.filter(session_id="sess-loop-nogrant").count() == 1
        assert (
            DeferredQuestion.objects.get(session_id="sess-loop-nogrant").audience == DeferredQuestion.Audience.INTERNAL
        )
