"""Only ``WorkerSocketOwner.retire`` deletes what a live worker leaves in the live directory."""

import ast
from collections.abc import Iterable

from tests.conformance._src_tree import every_src_module

_LIVE_MODULES = "teatree/agents/live_"
_DELETERS = frozenset({"unlink", "remove", "rmtree", "rmdir"})


def _retire(tree: ast.Module) -> Iterable[ast.FunctionDef]:
    for owner in tree.body:
        if isinstance(owner, ast.ClassDef) and owner.name == "WorkerSocketOwner":
            yield from (node for node in owner.body if isinstance(node, ast.FunctionDef) and node.name == "retire")


def _deleting_sites(modules: Iterable[tuple[str, ast.Module]]) -> list[str]:
    found: list[str] = []
    for path, tree in modules:
        if not path.startswith(_LIVE_MODULES):
            continue
        allowed = {id(node) for retire in _retire(tree) for node in ast.walk(retire)}
        found += [
            f"{path}:{node.lineno}"
            for node in ast.walk(tree)
            if id(node) not in allowed
            and (
                (isinstance(node, ast.Attribute) and node.attr in _DELETERS)
                or (isinstance(node, ast.Name) and node.id in _DELETERS)
            )
        ]
    return found


def test_only_retire_deletes_in_the_live_directory() -> None:
    assert _deleting_sites(every_src_module()) == []


def test_the_scan_sees_a_second_deleter() -> None:
    retire = "class WorkerSocketOwner:\n    def retire(socket_path):\n        socket_path.unlink(missing_ok=True)"
    planted = {
        "teatree/agents/live_federation.py": retire,
        "teatree/agents/live_client.py": "worker.unlink(missing_ok=True)",
        "teatree/agents/live_mailbox.py": "await asyncio.to_thread(path.unlink, missing_ok=True)",
        "teatree/agents/live_ingress.py": "from os import remove\nremove(path)",
        "teatree/agents/other.py": "scratch.unlink()",
    }

    assert _deleting_sites((name, ast.parse(source)) for name, source in planted.items()) == [
        "teatree/agents/live_client.py:1",
        "teatree/agents/live_mailbox.py:1",
        "teatree/agents/live_ingress.py:2",
    ]
