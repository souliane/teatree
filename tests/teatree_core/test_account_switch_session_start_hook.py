"""SessionStart `/login` account-switch advisory.

The advisory rides the single SessionStart stdout write via
``_merge_session_start_context``; it fires when the active account fingerprint
differs from the last-recovered one and stays silent otherwise. The pure
fingerprint reader is exercised against a synthetic ``~/.claude.json`` under a
patched ``Path.home``.
"""

import json
from pathlib import Path

import pytest

from hooks.scripts import session_start_bootstrap, session_start_delivery
from teatree.core.account_fingerprint import record_fingerprint

RECOVERY_COMMAND = "t3 setup recover-account-switch"


def _write_active_account(home: Path, account_uuid: str) -> None:
    (home / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"accountUuid": account_uuid}}),
        encoding="utf-8",
    )


@pytest.fixture
def staged_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return tmp_path


class TestAccountSwitchAdvisory:
    def test_no_record_no_advisory(self, staged_home: Path) -> None:
        _write_active_account(staged_home, "uuid-A")
        assert session_start_bootstrap._account_switch_advisory() is None

    def test_same_account_no_advisory(self, staged_home: Path) -> None:
        _write_active_account(staged_home, "uuid-A")
        record_fingerprint("uuid-A", home=staged_home)
        assert session_start_bootstrap._account_switch_advisory() is None

    def test_switch_emits_advisory(self, staged_home: Path) -> None:
        _write_active_account(staged_home, "uuid-B")
        record_fingerprint("uuid-A", home=staged_home)
        advisory = session_start_bootstrap._account_switch_advisory()
        assert advisory is not None
        assert "account switch detected" in advisory.lower()
        assert RECOVERY_COMMAND in advisory

    def test_merge_prepends_advisory_to_session_context(self, staged_home: Path) -> None:
        _write_active_account(staged_home, "uuid-B")
        record_fingerprint("uuid-A", home=staged_home)
        merged = session_start_bootstrap._merge_session_start_context(
            "BASE DIRECTIVE", "sess-1", "startup", session_start_delivery.StartClaims()
        )
        assert "BASE DIRECTIVE" in merged
        assert merged.index(RECOVERY_COMMAND) < merged.index("BASE DIRECTIVE")

    def test_merge_no_switch_leaves_context_unchanged(self, staged_home: Path) -> None:
        _write_active_account(staged_home, "uuid-A")
        record_fingerprint("uuid-A", home=staged_home)
        merged = session_start_bootstrap._merge_session_start_context(
            "BASE DIRECTIVE", "sess-1", "startup", session_start_delivery.StartClaims()
        )
        assert "account switch detected" not in merged.lower()


class TestDirectiveAgreesWithItsConsumer:
    """The advisory repeats every session until recovery runs, so both halves must name one."""

    def test_directive_names_the_bounded_recovery(self) -> None:
        assert RECOVERY_COMMAND in session_start_bootstrap._ACCOUNT_SWITCH_DIRECTIVE

    def test_consumer_documents_the_same_recovery(self) -> None:
        assert RECOVERY_COMMAND in (session_start_bootstrap._account_switch_advisory.__doc__ or "")

    def test_consumer_does_not_still_document_the_doctor_sweep(self) -> None:
        assert "t3 doctor" not in (session_start_bootstrap._account_switch_advisory.__doc__ or "")
