"""The secret-file-print gate: one module identity, on the PreToolUse chain, importable without Django.

Which commands it refuses is tested in SFP_TESTS.
These tests hold what the hook process relies on:

* ``hooks.scripts.secret_file_print_guard`` is one module object, so a helper patched here is the one the hook runs;
* the router runs ``handle_block_secret_file_print`` on every PreToolUse call;
* the module imports without Django: the live hook is a bare ``python3`` process with none configured.
"""

import subprocess
import sys
from pathlib import Path

import pytest

import hooks.scripts.hook_router as router
import hooks.scripts.secret_file_print_guard as sfp

_SCRIPTS_DIR = Path(router.__file__).resolve().parent


class TestCanonicalIdentity:
    def test_module_has_one_canonical_package_identity(self) -> None:
        assert sys.modules["hooks.scripts.secret_file_print_guard"] is sfp


class TestRegistration:
    def test_the_router_runs_it_on_every_pretooluse_call(self) -> None:
        assert sfp.handle_block_secret_file_print in router._HANDLERS["PreToolUse"]

    def test_patching_a_helper_reaches_the_handler(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Patching a helper of the module affects the handler the router drives — one module object."""
        monkeypatch.setattr(sfp, "_is_secret_print", lambda _command: False)
        event = {"session_id": "sib", "tool_name": "Bash", "tool_input": {"command": "cat ~/.netrc"}}
        # With _is_secret_print patched to False, the router-driven handler allows the
        # command it would otherwise deny — proving it reads this module's globals.
        assert sfp.handle_block_secret_file_print(event) is False


class TestColdImport:
    def test_imports_with_stdlib_only_no_django(self) -> None:
        """A fresh interpreter imports the sibling without Django configured or teatree loaded."""
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; sys.path.insert(0, sys.argv[1]); "
                    "import secret_file_print_guard as s; "
                    "assert 'django' not in sys.modules, 'django imported at module top'; "
                    "assert not any(m == 'teatree' or m.startswith('teatree.') for m in sys.modules), "
                    "'teatree imported at module top'; "
                    "print(s._is_secret_print('cat ~/.netrc'))"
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
