"""A gate or a hold is overruled only by an admin's expedite through teatree, never by a due date set on the forge.

The due date orders work (admission, the orchestrate lanes, the review channel, the board); the override reads the
priority-change history's one home, ``TicketPriorityChangeQuerySet.admin_expedited_ticket_ids``.
"""

import ast

from tests.conformance._src_tree import every_src_module

DUE_DATE_MODULE = "teatree.core.modelkit.due_date"
DUE_NOW_READS = frozenset({"due_now", "due_now_q", "due_now_rank", "due_now_urls", "due_now_annotation", "is_due_now"})
ADMIN_EXPEDITE = frozenset({"admin_expedited", "admin_expedited_ticket_ids"})
GATES = frozenset(
    {
        "teatree/core/models/ticket_wanted_record.py",
        "teatree/core/issue_writes/close_hold.py",
        "teatree/core/models/merge_clear.py",
        "teatree/core/models/ticket_introspection.py",
    }
)


def _names(tree: ast.Module) -> set[str]:
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    return names | {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}


def _imports_the_due_date(tree: ast.Module) -> bool:
    return any(isinstance(node, ast.ImportFrom) and node.module == DUE_DATE_MODULE for node in ast.walk(tree))


def test_no_gate_reads_the_due_date() -> None:
    modules = dict(every_src_module())
    readers = {
        path: sorted(_names(modules[path]) & DUE_NOW_READS)
        for path in GATES
        if _imports_the_due_date(modules[path]) or _names(modules[path]) & DUE_NOW_READS
    }

    assert readers == {}


def test_every_gate_reads_the_admin_expedite() -> None:
    modules = dict(every_src_module())

    assert sorted(path for path in GATES if not _names(modules[path]) & ADMIN_EXPEDITE) == []
