# test-path: cross-cutting — walks every src module for writes to one model; no single-module mirror.
"""A gate escape is granted, spent and released through ``GateEscapeManager`` only.

Every entry point (the hook token, the owner's card answer, the e2e waiver, the guard-rail ship gate) calls a
manager verb, so single use, expiry and the independent issuer are decided in one place.
"""

import ast

from tests.conformance._src_tree import every_src_module

_HOME = "teatree/core/models/gate_escape.py"
_MODEL = "GateEscape"
_ROW_WRITES = frozenset(
    {"create", "bulk_create", "get_or_create", "update_or_create", "update", "bulk_update", "delete", "save"}
)
_MANAGER_VERBS = frozenset({"record_agent", "record_grant", "grant_human", "consume_human", "release_human"})


def _chain(node: ast.AST) -> list[str]:
    names: list[str] = []
    while True:
        if isinstance(node, ast.Call):
            node = node.func
        elif isinstance(node, ast.Attribute):
            names.append(node.attr)
            node = node.value
        else:
            break
    if isinstance(node, ast.Name):
        names.append(node.id)
    return names[::-1]


def _writes_outside_the_manager(tree: ast.AST) -> list[int]:
    found: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        chain = _chain(node)
        builds_a_row = chain == [_MODEL]
        writes_rows = chain[:1] == [_MODEL] and bool(_ROW_WRITES.intersection(chain[1:]))
        if builds_a_row or writes_rows:
            found.append(node.lineno)
    return found


def _verbs_called(tree: ast.AST) -> set[str]:
    return {
        chain[-1]
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and (chain := _chain(node))[:2] == [_MODEL, "objects"]
    } & _MANAGER_VERBS


def test_no_module_but_the_manager_writes_a_gate_escape_row() -> None:
    found = {
        path: lines
        for path, tree in every_src_module()
        if path != _HOME and "/migrations/" not in path and (lines := _writes_outside_the_manager(tree))
    }

    assert found == {}


def test_every_manager_verb_has_a_caller_outside_the_manager() -> None:
    called: set[str] = set()
    for path, tree in every_src_module():
        if path != _HOME:
            called |= _verbs_called(tree)

    assert called == _MANAGER_VERBS


def test_a_direct_row_write_is_found() -> None:
    planted = ast.parse(
        "def spend(scope):\n"
        "    GateEscape.objects.filter(gate=scope.gate).update(recorded_at=None)\n"
        "    GateEscape.objects.create(gate=scope.gate)\n"
        "    GateEscape(gate=scope.gate).save()\n"
        "    return GateEscape.objects.consume_human(scope)\n"
    )

    assert _writes_outside_the_manager(planted) == [2, 3, 4, 4]
    assert _verbs_called(planted) == {"consume_human"}
