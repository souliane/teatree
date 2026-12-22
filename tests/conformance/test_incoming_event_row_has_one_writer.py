"""Whether an event is handled now or stored is decided in one place, the only one that writes an event row."""

import ast

from tests.conformance._src_tree import SRC_DIR, src_modules

_HOME = "core/views/_webhook_persistence.py"
_ROW_WRITES = frozenset({"create", "bulk_create", "get_or_create", "update_or_create", "acreate"})
_MODEL_NAMES = frozenset({"IncomingEvent", "event_model"})


def _names_the_model(node: ast.expr) -> bool:
    return any(isinstance(part, ast.Name) and part.id in _MODEL_NAMES for part in ast.walk(node))


def _writes_or_builds_a_row(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id == "IncomingEvent"
    return isinstance(func, ast.Attribute) and func.attr in _ROW_WRITES and _names_the_model(func.value)


def _row_sites(tree: ast.Module) -> int:
    return sum(isinstance(node, ast.Call) and _writes_or_builds_a_row(node) for node in ast.walk(tree))


def test_only_the_ingest_entry_point_writes_or_builds_an_event_row() -> None:
    sites = {path.relative_to(SRC_DIR).as_posix(): _row_sites(tree) for path, tree in src_modules()}

    assert {name for name, count in sites.items() if count} == {_HOME}


def test_a_second_writer_is_seen() -> None:
    planted = ast.parse(
        "IncomingEvent.objects.create(source='gitlab')\n"
        "event_model.objects.get_or_create(idempotency_key='k')\n"
        "IncomingEvent(source='gitlab').save()\n"
        "Ticket.objects.create()\n"
    )

    assert _row_sites(planted) == 3


def test_only_the_queue_manager_defines_the_live_handling_deadline() -> None:
    sites = [
        path.relative_to(SRC_DIR).as_posix()
        for path, tree in src_modules()
        for node in ast.walk(tree)
        if isinstance(node, ast.keyword) and node.arg == "next_retry_at__gt"
    ]
    assert sites == ["core/managers_inbound.py"]
