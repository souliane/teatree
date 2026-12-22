"""The raw-review-post gate: one module identity, on the PreToolUse chain, importable without Django.

Which commands it refuses is tested in RRP_TESTS.
These tests hold what the hook process relies on:

* ``hooks.scripts.raw_review_post_guard`` is one module object, so a helper patched here is the one the hook runs;
* the router runs ``handle_block_raw_review_post`` on every PreToolUse call;
* the regexes that tell a forge write from a read are defined once, in ``forge_api_detect``;
* the module imports without Django: the live hook is a bare ``python3`` process with none configured.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

import hooks.scripts.hook_router as router
import hooks.scripts.raw_review_post_guard as rrp
from hooks.scripts import forge_api_detect

_SCRIPTS_DIR = Path(router.__file__).resolve().parent


def _bash_event(command: str) -> dict:
    return {"session_id": "sib", "tool_name": "Bash", "tool_input": {"command": command}}


class TestCanonicalIdentity:
    def test_module_has_one_canonical_package_identity(self) -> None:
        assert sys.modules["hooks.scripts.raw_review_post_guard"] is rrp


class TestRegistration:
    def test_the_router_runs_it_on_every_pretooluse_call(self) -> None:
        assert rrp.handle_block_raw_review_post in router._HANDLERS["PreToolUse"]

    def test_the_shared_method_regexes_have_one_definition(self) -> None:
        """The effective-method regexes live in ``forge_api_detect``, not a second time in this gate."""
        for name in ("_REVIEW_POST_METHOD_RE", "_REVIEW_POST_BODY_FLAG_RE", "_GLAB_GH_API_RE"):
            assert hasattr(forge_api_detect, name), name
            assert not hasattr(rrp, name), name

    def test_the_handler_denies_a_real_review_write(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Non-vacuous: the handler denies a raw review POST."""
        command = "glab api projects/42/merge_requests/7/discussions -X POST -f body=hi"
        assert rrp.handle_block_raw_review_post(_bash_event(command)) is True
        deny = json.loads(capsys.readouterr().out.strip())
        assert deny["permissionDecision"] == "deny"

    def test_patching_a_helper_reaches_the_handler(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Patching the detection helper affects the handler the router drives — one module object."""
        monkeypatch.setattr(rrp, "is_raw_review_write", lambda _command: False)
        command = "glab api projects/42/merge_requests/7/discussions -X POST -f body=hi"
        assert rrp.handle_block_raw_review_post(_bash_event(command)) is not True


class TestColdImport:
    def test_imports_with_stdlib_only_no_django(self) -> None:
        """A fresh interpreter imports the sibling without Django configured or teatree loaded."""
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; sys.path.insert(0, sys.argv[1]); "
                    "import raw_review_post_guard as s; "
                    "assert 'django' not in sys.modules, 'django imported at module top'; "
                    "assert not any(m == 'teatree' or m.startswith('teatree.') for m in sys.modules), "
                    "'teatree imported at module top'; "
                    "print(s.handle_block_raw_review_post({'tool_name': 'Edit', 'tool_input': {}}))"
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
        assert result.stdout.strip() == "False"
