"""Tests for the ``t3 loop`` CLI commands (non-Django: stop, status, claim, owner).

The per-loop tick (``loops_tick --loop <name>``) lives in
``teatree_core/test_loops_tick_command.py``; no ``t3`` command ticks or starts a loop.
"""

import time
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from teatree.cli.loop import loop_app
from tests._loop_principal_env import pinned_loop_principal

runner = CliRunner()


class TestNoCommandTicksOrStartsALoopLocally:
    @pytest.mark.parametrize(
        "argv",
        [
            ["tick"],
            ["self-improve", "run"],
            ["self-improve", "start"],
            ["slack-answer", "run"],
            ["slack-answer", "start"],
            ["drain-queue", "run"],
            ["drain-queue", "start"],
        ],
    )
    def test_the_verb_does_not_exist(self, argv: list[str]) -> None:
        result = runner.invoke(loop_app, argv)

        assert result.exit_code == 2
        assert "No such command" in result.output


class TestStatusCommand:
    def test_returns_one_when_no_statusline_file_yet(self, tmp_path: Path) -> None:
        with patch("teatree.loop.statusline.default_path", return_value=tmp_path / "missing.txt"):
            result = runner.invoke(loop_app, ["status"])

        assert result.exit_code == 1
        assert "No statusline rendered yet" in result.stdout

    def test_emits_file_contents_when_present(self, tmp_path: Path) -> None:
        statusline_file = tmp_path / "sl.txt"
        statusline_file.write_text("running 0.0.1\n→ check 1\n", encoding="utf-8")
        with patch("teatree.loop.statusline.default_path", return_value=statusline_file):
            result = runner.invoke(loop_app, ["status"])

        assert result.exit_code == 0
        assert "running 0.0.1" in result.stdout
        assert "check 1" in result.stdout

    def _statusline_with_meta(self, tmp_path: Path, *, rendered_at: float) -> Path:
        statusline_file = tmp_path / "sl.txt"
        statusline_file.write_text("t3-teatree 3m · next tick 4m\n", encoding="utf-8")
        (tmp_path / "tick-meta.json").write_text(
            f'{{"cadence": 720, "rendered_at": {rendered_at}}}\n', encoding="utf-8"
        )
        return statusline_file

    def test_prepends_stale_banner_for_frozen_render(self, tmp_path: Path) -> None:
        statusline_file = self._statusline_with_meta(tmp_path, rendered_at=time.time() - 6 * 3600)
        with patch("teatree.loop.statusline.default_path", return_value=statusline_file):
            result = runner.invoke(loop_app, ["status"])

        assert result.exit_code == 0
        assert "statusline STALE" in result.stdout
        # The frozen content still follows the banner.
        assert "next tick 4m" in result.stdout

    def test_no_banner_for_fresh_render(self, tmp_path: Path) -> None:
        statusline_file = self._statusline_with_meta(tmp_path, rendered_at=time.time() - 30)
        with patch("teatree.loop.statusline.default_path", return_value=statusline_file):
            result = runner.invoke(loop_app, ["status"])

        assert result.exit_code == 0
        assert "statusline STALE" not in result.stdout
        assert "next tick 4m" in result.stdout


class TestStopCommand:
    """The durable loops are worker-driven; there is no native ``/loop`` cron mirror.

    Naming a ``/loop`` slot here sent the operator to unregister something that does
    not control the running loops — they keep ticking and the operator concludes the
    stop command is broken. A posture admitting nothing is what actually stops them.
    """

    def test_stop_names_the_posture_that_actually_stops_the_loops(self) -> None:
        result = runner.invoke(loop_app, ["stop"])

        assert result.exit_code == 0
        assert "preset use off" in result.stdout
        assert "/loop unregister" not in result.stdout


class TestClaimNextCommand:
    """``t3 loop claim-next`` delegates to the atomic claim command."""

    def test_loop_claim_next_command_exists_and_delegates(self) -> None:
        with (
            patch("django.setup"),
            patch("django.core.management.call_command") as call,
            pinned_loop_principal("sess-cli"),
        ):
            result = runner.invoke(loop_app, ["claim-next", "--json"])

        assert result.exit_code == 0, result.stdout
        call.assert_called_once_with("loop_dispatch", "claim-next", claimed_by_session="sess-cli", json_output=True)

    def test_loop_claim_next_passes_claimed_by(self) -> None:
        with (
            patch("django.setup"),
            patch("django.core.management.call_command") as call,
            pinned_loop_principal("sess-cli"),
        ):
            result = runner.invoke(loop_app, ["claim-next", "--claimed-by", "worker-7"])

        assert result.exit_code == 0, result.stdout
        call.assert_called_once_with(
            "loop_dispatch",
            "claim-next",
            claimed_by_session="sess-cli",
            claimed_by="worker-7",
        )

    def test_loop_claim_next_defaults_session_to_current_session_id(self) -> None:
        """An unset ``--claimed-by-session`` is resolved to the active session id."""
        with (
            patch("django.setup"),
            patch("django.core.management.call_command") as call,
            pinned_loop_principal("sess-auto"),
        ):
            result = runner.invoke(loop_app, ["claim-next"])

        assert result.exit_code == 0, result.stdout
        call.assert_called_once_with("loop_dispatch", "claim-next", claimed_by_session="sess-auto")

    def test_loop_claim_next_passes_explicit_session(self) -> None:
        """An explicit ``--claimed-by-session`` overrides the default resolution."""
        with (
            patch("django.setup"),
            patch("django.core.management.call_command") as call,
            pinned_loop_principal("should-not-be-used"),
        ):
            result = runner.invoke(loop_app, ["claim-next", "--claimed-by-session", "sess-explicit"])

        assert result.exit_code == 0, result.stdout
        call.assert_called_once_with("loop_dispatch", "claim-next", claimed_by_session="sess-explicit")

    def test_loop_claim_next_empty_session_when_unresolvable(self) -> None:
        """Inert: when no session resolves, an empty session is threaded through."""
        with (
            patch("django.setup"),
            patch("django.core.management.call_command") as call,
            pinned_loop_principal(),
        ):
            result = runner.invoke(loop_app, ["claim-next"])

        assert result.exit_code == 0, result.stdout
        call.assert_called_once_with("loop_dispatch", "claim-next", claimed_by_session="")


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestLoopOwnerCli:
    """``t3 loop claim/owner/release`` end-to-end through the mgmt command."""

    def test_claim_happy_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from teatree.core.models import LoopLease

        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "cli-session")
        result = runner.invoke(loop_app, ["claim"])

        assert result.exit_code == 0, result.stdout
        assert "claimed loop slot" in result.stderr
        assert LoopLease.objects.get(name="t3-master").session_id == "cli-session"

    def test_claim_without_session_id_exits_2(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        for key in ("CLAUDE_CODE_SESSION_ID", "T3_LOOP_SESSION_ID"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("T3_LOOP_REGISTRY_DIR", str(tmp_path / "no-registry"))
        result = runner.invoke(loop_app, ["claim"])

        assert result.exit_code == 2
        assert "refusing to claim loop ownership without a Claude session id" in result.stderr

    def test_owner_reports_live_holder(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from teatree.core.models import LoopLease

        LoopLease.objects.claim_ownership("t3-master", session_id="held-by")
        result = runner.invoke(loop_app, ["owner"])

        assert result.exit_code == 0
        assert "held-by" in result.stderr

    def test_owner_reports_unclaimed(self) -> None:
        result = runner.invoke(loop_app, ["owner"])

        assert result.exit_code == 0
        assert "unclaimed" in result.stderr

    def test_release_only_clears_own_claim(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from teatree.core.models import LoopLease

        LoopLease.objects.claim_ownership("t3-master", session_id="other-session")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "me")
        result = runner.invoke(loop_app, ["release"])

        assert result.exit_code == 0
        assert "nothing released" in result.stderr
        assert LoopLease.objects.get(name="t3-master").session_id == "other-session"

    def test_release_clears_when_holder(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from teatree.core.models import LoopLease

        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "me")
        LoopLease.objects.claim_ownership("t3-master", session_id="me")
        result = runner.invoke(loop_app, ["release"])

        assert result.exit_code == 0
        assert "released loop slot" in result.stderr
        assert LoopLease.objects.get(name="t3-master").session_id == ""

    def test_take_over_seizes_live_claim(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from teatree.core.models import LoopLease

        LoopLease.objects.claim_ownership("t3-master", session_id="hijacker")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "main")
        result = runner.invoke(loop_app, ["claim", "--take-over"])

        assert result.exit_code == 0
        assert "claimed loop slot" in result.stderr
        assert LoopLease.objects.get(name="t3-master").session_id == "main"

    def test_claim_without_take_over_is_blocked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from teatree.core.models import LoopLease

        LoopLease.objects.claim_ownership("t3-master", session_id="hijacker")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "main")
        result = runner.invoke(loop_app, ["claim"])

        assert result.exit_code == 0
        assert "held by session hijacker" in result.stderr
        assert LoopLease.objects.get(name="t3-master").session_id == "hijacker"

    def test_owner_json_shape(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import json

        from teatree.core.models import LoopLease

        LoopLease.objects.claim_ownership("t3-master", session_id="json-sess")
        result = runner.invoke(loop_app, ["owner", "--json"])

        assert result.exit_code == 0
        payload = json.loads(result.stdout)
        assert payload["owner_session"] == "json-sess"
        assert payload["is_live"] is True

    def test_custom_slot_is_independent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from teatree.core.models import LoopLease

        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "answer-sess")
        result = runner.invoke(loop_app, ["claim", "--slot", "loop-slack-answer-owner"])

        assert result.exit_code == 0
        assert LoopLease.objects.get(name="loop-slack-answer-owner").session_id == "answer-sess"

    def test_claim_driver_external_sets_the_driver(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The exact shape of the DRIVERLESS remediation `t3 loop claim --slot <slot> --driver external`.
        from teatree.core.models import LoopLease

        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "ext-session")
        result = runner.invoke(loop_app, ["claim", "--slot", "loop:dispatch", "--driver", "external"])

        assert result.exit_code == 0, result.stdout
        assert LoopLease.objects.get(name="loop:dispatch").driver == "external"

    def test_claim_invalid_driver_is_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "ext-session")
        result = runner.invoke(loop_app, ["claim", "--driver", "bogus"])

        assert result.exit_code == 2
        assert "invalid --driver" in result.stderr

    def test_claim_json_success_shape(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import json

        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "json-claimer")
        monkeypatch.setattr("teatree.loop.driver_detection.detect_driver", lambda: "")
        result = runner.invoke(loop_app, ["claim", "--json"])

        assert result.exit_code == 0
        payload = json.loads(result.stdout)
        assert payload == {
            "ok": True,
            "slot": "t3-master",
            "owner_session": "json-claimer",
            "driver": "",
            "driverless": True,
        }

    def test_claim_json_no_session_id_error_shape(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        import json

        for key in ("CLAUDE_CODE_SESSION_ID", "T3_LOOP_SESSION_ID"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("T3_LOOP_REGISTRY_DIR", str(tmp_path / "no-registry"))
        result = runner.invoke(loop_app, ["claim", "--json"])

        assert result.exit_code == 2
        payload = json.loads(result.stdout)
        assert payload["ok"] is False
        assert "without a Claude session id" in payload["error"]

    def test_release_json_shape(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import json

        from teatree.core.models import LoopLease

        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "rel-sess")
        LoopLease.objects.claim_ownership("t3-master", session_id="rel-sess")
        result = runner.invoke(loop_app, ["release", "--json"])

        assert result.exit_code == 0
        # `owner_session`/`you`/`forced` are load-bearing: a NOOP release must
        # name the holder and the caller, so an operator can see WHY it was a NOOP.
        assert json.loads(result.stdout) == {
            "ok": True,
            "slot": "t3-master",
            "owner_session": "rel-sess",
            "you": "rel-sess",
            "forced": False,
        }
