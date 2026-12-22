"""Every key the overlay writes into ``Ticket.extra`` survives the validation a transition writes back."""

import ast
from pathlib import Path

from teatree.instance_packages import INSTANCE_MODULES
from teatree.started_tickets import rounds
from tests._factory_owned import SRC_ROOT, instance_sources

_FACTORY = SRC_ROOT
_WRITES = ("set_keys", "merge_into_dicts", "append_to_lists")
_TICKET_RECEIVERS = ("ticket", "locked", "subject", "author", "reviewer")


def _constants(tree: ast.Module) -> dict[str, str]:
    return {
        target.id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def _imported(tree: ast.Module, path: Path) -> dict[str, str]:
    """Names imported from another overlay module, resolved to their string value there."""
    found: dict[str, str] = {}
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom) or not (node.module or "").startswith(INSTANCE_MODULES):
            continue
        source = SRC_ROOT.parent.joinpath(*node.module.split(".")).with_suffix(".py")
        if not source.exists():
            continue
        values = _constants(ast.parse(source.read_text()))
        found.update({alias.asname or alias.name: values[alias.name] for alias in node.names if alias.name in values})
    return found


def _receiver(call: ast.Call) -> str:
    value = getattr(call.func, "value", None)
    return value.id if isinstance(value, ast.Name) else getattr(value, "attr", "")


def _written_keys() -> dict[str, str]:
    """Each literal or constant key handed to a ticket's ``merge_extra``, with where it is written."""
    written: dict[str, str] = {}
    for path in instance_sources():
        tree = ast.parse(path.read_text())
        names = {**_imported(tree, path), **_constants(tree)}
        for call in ast.walk(tree):
            if not (isinstance(call, ast.Call) and getattr(call.func, "attr", "") == "merge_extra"):
                continue
            if not any(word in _receiver(call).lower() for word in _TICKET_RECEIVERS):
                continue
            for keyword in call.keywords:
                if keyword.arg not in _WRITES or not isinstance(keyword.value, ast.Dict):
                    continue
                for key in keyword.value.keys:
                    value = key.value if isinstance(key, ast.Constant) else names.get(getattr(key, "id", ""))
                    if isinstance(value, str):
                        written.setdefault(value, f"{path.relative_to(_FACTORY)}:{call.lineno}")
    return written


def test_the_scan_finds_the_keys_the_halt_order_depends_on() -> None:
    written = _written_keys()
    assert {"factory_started_ticket_anchor", "factory_operational_recovery", "factory_started_ticket_rounds"} <= set(
        written
    )


def test_every_key_the_overlay_writes_survives_the_transition_write_back() -> None:
    sentinel = {key: f"kept from {where}" for key, where in _written_keys().items()}

    kept = rounds.validated_extra(sentinel)

    assert sorted(key for key in sentinel if key not in kept) == []
