"""HARD INVARIANT: the PUBLIC-egress leak gate stays fail-CLOSED always.

The shared ``fail_open_or_deny`` helper (the self-rescue allowlist) relaxes the OVER-DENY gates
(skill-loading, protect-default-branch, validate-mr broken-env, block-uncovered-diff, agent-plan-gate).
It must NEVER relax the PUBLIC-egress leak gate — the quote-scanner deny on a PUBLIC surface and the
credential gate. Relaxing a leak block is a regression, not a lockout rescue.

These regression tests assert that a public-surface quote match and a credential shape deny, and that
neither handler ever consults the relax helper.
"""

import json
import sys
from pathlib import Path

import pytest

from hooks.scripts import pretooluse_deny
from hooks.scripts.quote_scanner_gate import handle_quote_scanner_pretool
from hooks.scripts.secret_publish_gate import handle_block_secret_in_publish
from teatree.hooks import _repo_visibility


@pytest.fixture
def public_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Pin the quote-scanner ledger root under ``tmp_path`` and CONFIRM the ``teatree`` target public.

    The leak gate scopes to an affirmatively-public destination, so it only reaches its
    deny once the target is confirmed public.
    """
    monkeypatch.setenv("T3_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(_repo_visibility, "probe_visibility", lambda _slug: "PUBLIC")
    return tmp_path


def _bash(command: str) -> dict[str, object]:
    return {"tool_name": "Bash", "tool_input": {"command": command}}


class TestQuoteScannerLeakGateStaysClosed:
    def test_public_quote_leak_denies(self, public_target: Path, capsys: pytest.CaptureFixture[str]) -> None:
        # A PUBLIC posting surface (gh pr create) carrying a verbatim user-quote pattern.
        data = _bash('gh pr create --repo souliane/teatree --title t --body "## User ask (verbatim)\nplease ship now"')
        blocked = handle_quote_scanner_pretool(data)
        assert blocked is True, "PUBLIC quote leak must stay fail-closed"
        decision = json.loads(capsys.readouterr().out)
        assert decision["permissionDecision"] == "deny"
        assert "quote-scanner" in decision["permissionDecisionReason"]


class TestSecretGateStaysClosed:
    def test_a_secret_in_a_post_denies(self, public_target: Path, capsys: pytest.CaptureFixture[str]) -> None:
        data = _bash('gh issue create --repo souliane/teatree --title t --body "deploy key AKIAIOSFODNN7EXAMPLE now"')
        blocked = handle_block_secret_in_publish(data)
        assert blocked is True, "a secret must stay fail-closed"
        decision = json.loads(capsys.readouterr().out)
        assert decision["permissionDecision"] == "deny"
        assert "secret" in decision["permissionDecisionReason"].lower()


def _record_relax_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace the relax helper in every hook module that holds it: a gate binds it by name at import."""
    calls: list[str] = []
    holders = [
        module
        for name, module in list(sys.modules.items())
        if name.startswith("hooks.scripts.") and hasattr(module, "fail_open_or_deny")
    ]
    assert pretooluse_deny in holders
    for module in holders:
        monkeypatch.setattr(module, "fail_open_or_deny", lambda _data, reason, **_: calls.append(reason) or False)
    return calls


class TestLeakGateNeverRoutesThroughTheRelaxHelper:
    """The leak handlers must not even CALL ``fail_open_or_deny``.

    A stricter guard than the behavioural tests above: the public-egress handlers run to a deny
    without the relax helper ever being consulted. If a future refactor routes the leak path
    through it, this trips.
    """

    def test_quote_handler_does_not_call_the_relax_helper(
        self, public_target: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        calls = _record_relax_calls(monkeypatch)
        handle_quote_scanner_pretool(
            _bash('gh pr create --repo souliane/teatree --title t --body "## User ask (verbatim)\nship"')
        )
        capsys.readouterr()
        assert calls == [], "the PUBLIC leak gate must NEVER route through the relax helper"

    def test_secret_handler_does_not_call_the_relax_helper(
        self, public_target: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        calls = _record_relax_calls(monkeypatch)
        handle_block_secret_in_publish(
            _bash('gh issue create --repo souliane/teatree --title t --body "key AKIAIOSFODNN7EXAMPLE"')
        )
        capsys.readouterr()
        assert calls == [], "the credential gate must NEVER route through the relax helper"
