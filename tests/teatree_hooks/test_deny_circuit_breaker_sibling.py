"""The repeated-denial circuit breaker: one module identity, called by the deny writer, importable without Django.

How it counts a streak, and when it relaxes or escalates, is tested in ``test_hook_router_deny_circuit_breaker.py``
through a real hook process. These tests hold what that process relies on:

* ``hooks.scripts.deny_circuit_breaker`` is one module object, so a helper patched here is the one the hook runs;
* ``pretooluse_deny`` sends every refusal through it;
* the module imports without Django: the live hook is a bare ``python3`` process with none configured.
"""

import subprocess
import sys
from pathlib import Path

import pytest

import hooks.scripts.deny_circuit_breaker as dcb
import hooks.scripts.hook_router as router
import hooks.scripts.secret_publish_gate as secret_gate
from hooks.scripts import hook_context, pretooluse_deny, state_files

_SCRIPTS_DIR = Path(router.__file__).resolve().parent


class TestCanonicalIdentity:
    def test_module_has_one_canonical_package_identity(self) -> None:
        assert sys.modules["hooks.scripts.deny_circuit_breaker"] is dcb


class TestTheDenyWriterRunsTheBreaker:
    def test_the_writer_calls_this_breaker(self) -> None:
        assert pretooluse_deny.apply_deny_circuit_breaker is dcb.apply_deny_circuit_breaker


class TestLeakGateNeverGranted:
    """The PUBLIC-egress leak deny is never suppressible by a confirmed-FP grant.

    The secret / quote-scanner leak path is fail-CLOSED always. Even with a
    ``[fp-confirmed:]`` token on the call, the breaker keeps denying it — while a
    non-leak deny carrying the same token is suppressed.

    The reason comes from the real formatter, never a literal: a hardcoded string
    proves the matcher matches what it was handed and nothing about the messages the
    system emits. The whole family is enumerated in
    ``test_deny_circuit_breaker_leak_family.py``.
    """

    def _ctx(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str) -> None:
        monkeypatch.setattr(state_files, "STATE_DIR", tmp_path)  # module constant, resolved at import
        monkeypatch.setattr(hook_context, "CURRENT_EVENT", "PreToolUse")
        monkeypatch.setattr(
            hook_context,
            "CURRENT_DATA",
            {"session_id": "leak", "tool_name": "Bash", "tool_input": {"command": command}},
        )

    def test_leak_deny_with_fp_confirmed_token_still_denies(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._ctx(monkeypatch, tmp_path, "glab mr note 1 -m body [fp-confirmed: not a leak]")
        decision = dcb.apply_deny_circuit_breaker(secret_gate._CREDENTIAL_DENY)
        assert decision.allow is False, "a leak deny is never grantable, token or not"

    def test_a_non_grantable_gate_id_with_fp_confirmed_token_still_denies(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._ctx(monkeypatch, tmp_path, "git push --force origin HEAD:main [fp-confirmed: mine]")
        for gate_id in dcb.NON_GRANTABLE_GATE_IDS:
            decision = dcb.apply_deny_circuit_breaker("BLOCKED: force push to a colleague's branch.", gate_id=gate_id)
            assert decision.allow is False, gate_id

    def test_only_force_or_delete_push_and_the_bypass_gate_are_non_grantable(self) -> None:
        assert {"foreign_branch_push_force_delete", "gate_bypass"} == dcb.NON_GRANTABLE_GATE_IDS
        assert "foreign_branch_push" not in dcb.NON_GRANTABLE_GATE_IDS

    def test_a_forged_grant_line_does_not_reopen_the_gate_bypass_gate(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._ctx(monkeypatch, tmp_path, "t3 teatree gate skill-loading disable")
        monkeypatch.setattr(dcb, "_fp_grant_exists", lambda *_args: True)
        decision = dcb.apply_deny_circuit_breaker("BLOCKED: a gate bypass.", gate_id="gate_bypass")
        assert decision.allow is False


class TestCallSignatureDiscrimination:
    """The call signature distinguishes commands and folds out escape tokens."""

    def test_bash_signature_keeps_legacy_token(self) -> None:
        tokened = dcb._call_signature(
            {"tool_name": "Bash", "tool_input": {"command": "uv run pytest -q [fp-confirmed: known]"}}
        )
        plain = dcb._call_signature({"tool_name": "Bash", "tool_input": {"command": "uv run pytest -q"}})
        assert tokened != plain

    def test_distinct_commands_have_distinct_signatures(self) -> None:
        a = dcb._call_signature({"tool_name": "Bash", "tool_input": {"command": "git commit --no-verify -m first"}})
        b = dcb._call_signature({"tool_name": "Bash", "tool_input": {"command": "git commit --no-verify -m second"}})
        assert a != b

    def test_edit_signature_keys_on_file_path(self) -> None:
        sig = dcb._call_signature({"tool_name": "Edit", "tool_input": {"file_path": "/repo/src/a.py"}})
        assert sig == "/repo/src/a.py"

    def test_non_bash_edit_tool_signature_is_tool_name(self) -> None:
        assert dcb._call_signature({"tool_name": "Task", "tool_input": {"prompt": "x"}}) == "task"

    def test_malformed_data_yields_empty_signature(self) -> None:
        assert dcb._call_signature({"tool_name": "Bash", "tool_input": None}) == ""

    @pytest.mark.parametrize("tool_name", ["AskUserQuestion"])
    def test_question_call_signature_keys_on_its_questions(self, tool_name: str) -> None:
        def signature(question: str) -> str:
            return dcb._call_signature({"tool_name": tool_name, "tool_input": {"questions": [{"question": question}]}})

        assert signature("Merge ticket 42 now?") != signature("Merge ticket 43 today?")
        assert signature("Merge ticket 42 now? [gate-escape:block-standing-grant-ask: asked]") == signature(
            "Merge ticket 42 now?"
        )


class TestGrantStoreEdgeCases:
    """The grant store is crash-proof and idempotent."""

    def test_empty_session_never_grants(self) -> None:
        assert dcb._fp_grant_exists("", "fp") is False
        dcb._record_fp_grant("", "fp")  # no-op, must not raise

    def test_record_is_idempotent(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setattr(state_files, "STATE_DIR", tmp_path)  # module constant, resolved at import
        dcb._record_fp_grant("s", "fp-abc")
        dcb._record_fp_grant("s", "fp-abc")
        grants = (tmp_path / "s.fp-grants").read_text(encoding="utf-8").splitlines()
        assert grants.count("fp-abc") == 1, "a repeated grant is deduped, not appended twice"
        assert dcb._fp_grant_exists("s", "fp-abc") is True

    def test_prerecorded_grant_suppresses_matching_deny(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """A grant recorded earlier suppresses the identical FP without re-prompting."""
        monkeypatch.setattr(state_files, "STATE_DIR", tmp_path)
        data = {"session_id": "s", "tool_name": "Bash", "tool_input": {"command": "npm run build"}}
        reason = "BLOCKED: the orchestrator ran a heavy command: `npm run build`."
        monkeypatch.setattr(hook_context, "CURRENT_EVENT", "PreToolUse")
        monkeypatch.setattr(hook_context, "CURRENT_DATA", data)
        fingerprint = dcb._deny_fingerprint(dcb._deny_gate_id(reason), reason, dcb._call_signature(data))
        dcb._record_fp_grant("s", fingerprint)
        assert dcb.apply_deny_circuit_breaker(reason).allow is True


class TestColdImport:
    def test_imports_with_stdlib_only_no_django(self) -> None:
        """A fresh interpreter imports the sibling without Django configured or teatree loaded."""
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; sys.path.insert(0, sys.argv[1]); "
                    "import deny_circuit_breaker as d; "
                    "assert 'django' not in sys.modules, 'django imported at module top'; "
                    "assert not any(m == 'teatree' or m.startswith('teatree.') for m in sys.modules), "
                    "'teatree imported at module top'; "
                    "print(d.deny_is_ux_gate('SKILL LOADING ENFORCEMENT: x'))"
                ),
                str(_SCRIPTS_DIR),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
            env={"PATH": "/usr/bin:/bin"},
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "True"
