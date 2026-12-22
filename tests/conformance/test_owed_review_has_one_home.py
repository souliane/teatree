"""Whether a failed task on a settled ticket is still retryable has one home, and a scan finds every reader."""

import ast
from collections import defaultdict
from functools import cache
from pathlib import Path

from tests.conformance._src_tree import every_src_module, relative_modules, walk_nodes

SRC = Path(__file__).resolve().parents[2] / "src"
OWED = "teatree/core/models/ticket_external_review.py"
OWED_MODULE = "teatree.core.models.ticket_external_review"
REVIEW_STATE = "teatree/core/modelkit/review_state.py"
NEWEST = "teatree/core/models/newest_task.py"
HOMES = {
    "live_tickets": OWED,
    "live_failed_tasks": OWED,
    "reviewer_candidates": OWED,
    "review_discharged_at": REVIEW_STATE,
    "armed_head_undischarged": REVIEW_STATE,
    "review_window_start": REVIEW_STATE,
    "review_window_after": REVIEW_STATE,
    "in_review_window": "teatree/core/models/task_repair_queries.py",
    "newest_of": NEWEST,
    "newest_of_its_ticket": NEWEST,
    "_run_head_elsewhere": OWED,
    "settled_states": "teatree/core/models/ticket_state_sets.py",
}
ENTRY_POINTS = frozenset({"live_tickets", "live_failed_tasks"})
#: What a reader would name to write its own copy of the rule.
OWN_RULE = frozenset({"REVIEW_DELIVERED", "pre_ship_states"})
#: Functions the scan flags whose ticket-state filter makes another decision than "is this ticket settled".
OTHER_DECISIONS = {
    "teatree/core/factory/parked_tickets.py::_aged_parked_queryset": "a ticket in review waits on a person",
    "teatree/core/checking_remaining.py::load": "the ticket-state filter reads open pull requests",
}


def _modules(root: Path) -> dict[str, ast.Module]:
    if root == SRC:
        return dict(every_src_module())
    return relative_modules(root)


@cache
def _functions(tree: ast.Module) -> list[ast.FunctionDef]:
    return [node for node in walk_nodes(tree) if isinstance(node, ast.FunctionDef)]


def _definers(root: Path) -> dict[str, set[str]]:
    found: dict[str, set[str]] = defaultdict(set)
    for path, tree in _modules(root).items():
        for function in _functions(tree):
            found[function.name].add(path)
    return found


def _names(tree: ast.AST) -> set[str]:
    return {
        name
        for node in walk_nodes(tree)
        if isinstance(node, ast.Name | ast.Attribute)
        and (name := getattr(node, "id", None) or getattr(node, "attr", None))
    }


def _readers(root: Path) -> dict[str, ast.Module]:
    return {
        path: tree
        for path, tree in _modules(root).items()
        for node in walk_nodes(tree)
        if isinstance(node, ast.ImportFrom)
        and node.module == OWED_MODULE
        and {alias.name for alias in node.names} & ENTRY_POINTS
    }


def _module_name(path: str) -> str:
    return path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")


def _builds_failed_tasks(function: ast.FunctionDef) -> bool:
    return any(
        isinstance(node, ast.keyword)
        and (node.arg or "").startswith("status")
        and any(isinstance(part, ast.Attribute) and part.attr == "FAILED" for part in ast.walk(node.value))
        for node in ast.walk(function)
    )


def _called_names(function: ast.FunctionDef) -> set[str]:
    return {
        name
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and (name := getattr(node.func, "id", None) or getattr(node.func, "attr", None))
    }


def _failed_task_readers(modules: dict[str, ast.Module]) -> dict[str, set[str]]:
    """Per module, the functions that build a FAILED population or call one that does, in it or imported into it."""
    calls = {
        path: {function.name: _called_names(function) for function in _functions(tree)}
        for path, tree in modules.items()
    }
    readers = {
        path: {function.name for function in _functions(tree) if _builds_failed_tasks(function)}
        for path, tree in modules.items()
    }
    by_module = {_module_name(path): path for path in modules}
    imported = {
        path: {
            alias.asname or alias.name: (source, alias.name)
            for node in walk_nodes(tree)
            if isinstance(node, ast.ImportFrom) and (source := by_module.get(node.module or ""))
            for alias in node.names
        }
        for path, tree in modules.items()
    }
    grew = True
    while grew:
        grew = False
        for path, functions in calls.items():
            known = readers[path] | {
                local for local, (source, name) in imported[path].items() if name in readers[source]
            }
            for name, called in functions.items():
                if name not in readers[path] and called & known:
                    readers[path].add(name)
                    grew = True
    return readers


def _ticket_aliases(function: ast.FunctionDef) -> set[str]:
    return {
        target.id
        for node in ast.walk(function)
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Attribute) and node.value.attr == "ticket"
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def _is_a_tasks_ticket_attribute(node: ast.AST, attr: str, aliases: set[str]) -> bool:
    if not isinstance(node, ast.Attribute) or node.attr != attr:
        return False
    owner = node.value
    return (isinstance(owner, ast.Attribute) and owner.attr == "ticket") or (
        isinstance(owner, ast.Name) and owner.id in aliases
    )


def _filters_tickets_by_state(function: ast.FunctionDef) -> bool:
    return any(
        (isinstance(node, ast.keyword) and (node.arg or "").startswith("state"))
        or (isinstance(node, ast.Attribute) and node.attr in {"is_settled", "_SETTLED_STATES"})
        for node in ast.walk(function)
    )


def _narrows_by_ticket_state(function: ast.FunctionDef) -> bool:
    aliases = _ticket_aliases(function)
    scopes_to_tickets = any(
        isinstance(node, ast.keyword) and (node.arg or "").startswith("ticket") and (node.arg or "").endswith("__in")
        for node in ast.walk(function)
    )
    return (scopes_to_tickets and _filters_tickets_by_state(function)) or any(
        (isinstance(node, ast.keyword) and (node.arg or "").startswith("ticket__state"))
        or _is_a_tasks_ticket_attribute(node, "is_settled", aliases)
        or (
            isinstance(node, ast.Compare)
            and _is_a_tasks_ticket_attribute(node.left, "state", aliases)
            and any(isinstance(op, ast.In | ast.NotIn) for op in node.ops)
        )
        for node in ast.walk(function)
    )


def _bypassing_readers(root: Path) -> set[str]:
    """Functions outside the home reading FAILED tasks, directly or through a helper, and narrowing by ticket state."""
    modules = _modules(root)
    readers = _failed_task_readers(modules)
    return {
        f"{path}::{function.name}"
        for path, tree in modules.items()
        if path != OWED
        for function in _functions(tree)
        if function.name in readers[path] and _narrows_by_ticket_state(function)
    }


def _reads_a_state_set_accessor(value: ast.expr) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr.endswith("_states")
        and getattr(node.func.value, "id", None) == "Ticket"
        for node in ast.walk(value)
    )


def _hand_kept_settled_sets(root: Path) -> dict[str, str]:
    return {
        f"{path}:{keyword.lineno}": ast.unparse(keyword.value)
        for path, tree in _modules(root).items()
        for node in walk_nodes(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) in ENTRY_POINTS
        for keyword in node.keywords
        if keyword.arg == "settled" and not _reads_a_state_set_accessor(keyword.value)
    }


def test_each_part_of_the_rule_is_defined_once() -> None:
    definers = _definers(SRC)

    assert {name: definers[name] for name in HOMES} == {name: {home} for name, home in HOMES.items()}


def test_no_reader_narrows_failed_tasks_by_ticket_state_itself() -> None:
    assert _bypassing_readers(SRC) == set(OTHER_DECISIONS)


def test_every_settled_set_handed_to_the_home_is_read_from_the_ticket_model() -> None:
    assert _hand_kept_settled_sets(SRC) == {}


def test_no_reader_writes_its_own_copy_of_the_rule() -> None:
    readers = _readers(SRC)

    assert {path: _names(tree) & OWN_RULE for path, tree in readers.items()} == {path: set() for path in readers}
    assert len(readers) >= len(ENTRY_POINTS)


def test_the_scans_see_each_way_around_the_home(tmp_path: Path) -> None:
    (tmp_path / "copy.py").write_text("def live_tickets(tickets):\n    return list(tickets)\n", encoding="utf-8")
    (tmp_path / "exclude.py").write_text(
        "def rows():\n"
        "    failed = Task.objects.filter(status=Task.Status.FAILED)\n"
        "    return failed.exclude(ticket__state__in=Ticket.settled_states())\n",
        encoding="utf-8",
    )
    (tmp_path / "loop.py").write_text(
        "def rows():\n"
        "    for task in Task.objects.filter(status=Task.Status.FAILED):\n"
        "        if task.ticket.is_settled:\n"
        "            continue\n",
        encoding="utf-8",
    )
    (tmp_path / "member.py").write_text(
        "def rows():\n"
        "    failed = Task.objects.filter(status=Task.Status.FAILED)\n"
        "    return [task for task in failed if task.ticket.state not in DONE]\n",
        encoding="utf-8",
    )
    (tmp_path / "alias.py").write_text(
        "def rows():\n"
        "    for task in Task.objects.filter(status=Task.Status.FAILED):\n"
        "        ticket = task.ticket\n"
        "        if ticket.is_settled:\n"
        "            continue\n",
        encoding="utf-8",
    )
    (tmp_path / "helper.py").write_text(
        "def failed():\n"
        "    return Task.objects.filter(status=Task.Status.FAILED)\n"
        "def rows():\n"
        "    return failed().exclude(ticket__state__in=DONE)\n",
        encoding="utf-8",
    )
    (tmp_path / "caller.py").write_text(
        "from helper import failed\ndef rows():\n    return [task for task in failed() if task.ticket.state in DONE]\n",
        encoding="utf-8",
    )
    (tmp_path / "subquery.py").write_text(
        "def rows():\n"
        "    settled = Ticket.objects.filter(state__in=Ticket.settled_states())\n"
        "    return Task.objects.filter(status=Task.Status.FAILED).exclude(ticket__in=settled)\n",
        encoding="utf-8",
    )
    (tmp_path / "routed.py").write_text(
        f"from {OWED_MODULE} import live_failed_tasks\n"
        "def rows():\n"
        "    failed = Task.objects.filter(status=Task.Status.FAILED)\n"
        "    return live_failed_tasks(failed, settled=Ticket.settled_states())\n"
        "def kept():\n"
        "    return live_failed_tasks(failed, settled=(Ticket.State.MERGED, *DONE))\n",
        encoding="utf-8",
    )
    (tmp_path / "copied.py").write_text(
        f"from {OWED_MODULE} import live_tickets\n"
        "owed = [t for t in live_tickets(rows) if t.state != Ticket.State.REVIEW_DELIVERED]\n",
        encoding="utf-8",
    )

    assert _definers(tmp_path)["live_tickets"] == {"copy.py"}
    assert _bypassing_readers(tmp_path) == {
        f"{module}.py::rows" for module in ("exclude", "loop", "member", "alias", "helper", "caller", "subquery")
    }
    assert list(_hand_kept_settled_sets(tmp_path).values()) == ["(Ticket.State.MERGED, *DONE)"]
    assert {path: _names(tree) & OWN_RULE for path, tree in _readers(tmp_path).items()} == {
        "routed.py": set(),
        "copied.py": {"REVIEW_DELIVERED"},
    }
