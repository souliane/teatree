"""The bounded-wait gate: one module identity, on the PreToolUse chain, importable without Django.

Which commands it refuses is tested in ``tests/teatree_hooks/test_unbounded_wait_pretool_gate.py``.
These tests hold what the hook process relies on:

* ``hooks.scripts.unbounded_wait_guard`` is one module object, so a helper patched here is the one the hook runs;
* the router runs ``handle_block_unbounded_wait`` on every PreToolUse call;
* the module imports without Django: the live hook is a bare ``python3`` process with none configured.
"""

import subprocess
import sys
from pathlib import Path

import hooks.scripts.hook_router as router
import hooks.scripts.unbounded_wait_guard as guard

_SCRIPTS_DIR = Path(router.__file__).resolve().parent


class TestCanonicalIdentity:
    def test_module_has_one_canonical_package_identity(self) -> None:
        assert sys.modules["hooks.scripts.unbounded_wait_guard"] is guard


class TestRegistration:
    def test_it_is_on_the_pretooluse_chain(self) -> None:
        assert guard.handle_block_unbounded_wait in router._HANDLERS["PreToolUse"]


class TestColdImport:
    def test_imports_with_stdlib_only_no_django(self) -> None:
        """A fresh interpreter imports the sibling without Django configured or teatree loaded."""
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; sys.path.insert(0, sys.argv[1]); "
                    "import unbounded_wait_guard as s; "
                    "assert 'django' not in sys.modules, 'django imported at module top'; "
                    "assert not any(m == 'teatree' or m.startswith('teatree.') for m in sys.modules), "
                    "'teatree imported at module top'; "
                    "print(s.handle_block_unbounded_wait({'tool_name': 'Edit', 'tool_input': {}}))"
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
