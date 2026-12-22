# test-path: cross-cutting — reads hooks/scripts/hook_router.py; no src/teatree/ mirror.
"""The router chooses, it does not judge: every handler and helper lives in a module of its own.

A gate written into ``hooks/scripts/hook_router.py`` would need no import, so nothing else would stop the file from
growing back into the place where every hook rule lives. A new handler goes in ``hooks/scripts/<concern>.py`` and gets
one import and one line in ``_HANDLERS``.
"""

import ast
from pathlib import Path

import hooks.scripts.hook_router as router


def _defined_in(source: str) -> list[str]:
    """Every function and class *source* defines, nested ones included."""
    kinds = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Lambda
    return [getattr(node, "name", "<lambda>") for node in ast.walk(ast.parse(source)) if isinstance(node, kinds)]


def test_the_router_defines_only_its_entry() -> None:
    assert _defined_in(Path(router.__file__).read_text(encoding="utf-8")) == ["main"]


def test_a_gate_written_into_the_router_is_seen() -> None:
    source = "def main():\n    def helper(): ...\n\nasync def handle_x(data): ...\n\ncheck = lambda data: True\n"

    assert sorted(_defined_in(source)) == ["<lambda>", "handle_x", "helper", "main"]


def test_every_registered_handler_comes_from_another_module() -> None:
    handlers = [handler for event in router._HANDLERS.values() for handler in event]

    assert handlers
    assert [handler.__name__ for handler in handlers if handler.__module__ == router.__name__] == []
