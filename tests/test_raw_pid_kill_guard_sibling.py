"""The raw-pid-kill gate: one module identity, on the PreToolUse chain, importable without Django.

Which commands it refuses is tested in RPK_TESTS.
These tests hold what the hook process relies on:

* ``hooks.scripts.raw_pid_kill_guard`` is one module object, so a helper patched here is the one the hook runs;
* the router runs ``handle_block_raw_pid_kill`` on every PreToolUse call;
* the module imports without Django: the live hook is a bare ``python3`` process with none configured.
"""

import subprocess
import sys
from pathlib import Path

import pytest

import hooks.scripts.hook_router as router
import hooks.scripts.raw_pid_kill_guard as rpk

_SCRIPTS_DIR = Path(router.__file__).resolve().parent


class TestCanonicalIdentity:
    def test_module_has_one_canonical_package_identity(self) -> None:
        assert sys.modules["hooks.scripts.raw_pid_kill_guard"] is rpk


class TestRegistration:
    def test_the_router_runs_it_on_every_pretooluse_call(self) -> None:
        assert rpk.handle_block_raw_pid_kill in router._HANDLERS["PreToolUse"]

    def test_patching_a_helper_reaches_the_handler(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Patching a helper of the module affects the handler the router drives — one module object."""

        def _raise() -> None:
            raise RuntimeError

        monkeypatch.setattr(rpk, "_teatree_src_on_path", _raise)
        event = {"session_id": "sib", "tool_name": "Bash", "tool_input": {"command": "kill 4242"}}
        # With the src bootstrap patched to raise, the router-driven handler fails
        # OPEN (returns False) on the command it would otherwise deny — proving it
        # reads this module's globals.
        assert rpk.handle_block_raw_pid_kill(event) is False


class TestColdImport:
    def test_imports_with_stdlib_only_no_django(self) -> None:
        """A fresh interpreter imports the sibling without Django configured or teatree loaded."""
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; sys.path.insert(0, sys.argv[1]); "
                    "import raw_pid_kill_guard as s; "
                    "assert 'django' not in sys.modules, 'django imported at module top'; "
                    "assert not any(m == 'teatree' or m.startswith('teatree.') for m in sys.modules), "
                    "'teatree imported at module top'; "
                    "print(s.handle_block_raw_pid_kill({'tool_name': 'Edit', 'tool_input': {}}))"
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
