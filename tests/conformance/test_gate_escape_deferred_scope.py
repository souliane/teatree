# test-path: cross-cutting — walks hooks/scripts and src/teatree; no single-module mirror.
import ast
import json

from hooks.scripts.gate_escape import DEFERRED_AUDIT_GATES
from teatree.hooks.gate_escape import EscapePolicy, policy_for
from tests.conformance._src_tree import REPO_ROOT, SRC_DIR, parsed_modules

_HOOKS = REPO_ROOT / "hooks"
_REPLAY = "gate_escape_deferred.py"


def _modules_naming(needle: str) -> set[str]:
    return {
        path.name
        for root in (_HOOKS / "scripts", SRC_DIR)
        for path, tree in parsed_modules(root)
        for node in ast.walk(tree)
        if needle in {getattr(node, "id", None), getattr(node, "value", None)}
    }


def test_only_the_two_named_gates_defer() -> None:
    assert frozenset({"unapprovable_author_create"}) == DEFERRED_AUDIT_GATES
    assert all(policy_for(gate) is EscapePolicy.AUDITED for gate in DEFERRED_AUDIT_GATES)
    assert _modules_naming("DEFERRED_AUDIT_GATES") == {"gate_escape.py"}
    assert _modules_naming("gate-escape-pending") == {_REPLAY}


def test_session_start_respawns_the_leftover_replays() -> None:
    hooks = json.loads((_HOOKS / "factory-hooks.json").read_text(encoding="utf-8"))["hooks"]
    commands = [hook["command"] for entry in hooks["SessionStart"] for hook in entry["hooks"]]
    assert sum(command.endswith(f"/hooks/scripts/{_REPLAY}") for command in commands) == 1
