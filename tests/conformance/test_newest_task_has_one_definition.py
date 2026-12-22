"""Which task is the newest has one home: ``newest_of`` orders them, and no read of a ticket's tasks orders its own."""

import ast
import re
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/core/models/newest_task.py"
NEWEST_FIRST_KEY = re.compile(r"-(?:pk|id|\w+_at)")


def _chain(node: ast.AST) -> list[str]:
    """The attribute and call names of a method chain, outermost first, down to the name it starts on."""
    names: list[str] = []
    while True:
        if isinstance(node, ast.Call):
            node = node.func
        elif isinstance(node, ast.Attribute):
            names.append(node.attr)
            node = node.value
        else:
            if isinstance(node, ast.Name):
                names.append(node.id)
            return names


def _reads_tasks(names: list[str]) -> bool:
    return "tasks" in names or ("Task" in names and "objects" in names)


def _own_orderings(root: Path) -> list[str]:
    found = []
    for path in (found for found in python_files(root) if found.relative_to(root).as_posix() != HOME):
        for call in (
            node for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))) if isinstance(node, ast.Call)
        ):
            names = _chain(call)
            descending = any(
                isinstance(inner, ast.Call)
                and isinstance(inner.func, ast.Attribute)
                and inner.func.attr == "order_by"
                and inner.args[:1] != []
                and isinstance(leading := inner.args[0], ast.Constant)
                and NEWEST_FIRST_KEY.fullmatch(str(leading.value)) is not None
                for inner in ast.walk(call.func)
            )
            newest_created = names[:1] == ["aggregate"] and any(
                isinstance(arg, ast.Call)
                and _chain(arg)[:1] == ["Max"]
                and any(isinstance(inner, ast.Constant) and inner.value == "created_at" for inner in arg.args)
                for arg in (*call.args, *(keyword.value for keyword in call.keywords))
            )
            if _reads_tasks(names) and ((names[:1] == ["first"] and descending) or newest_created):
                found.append(f"{path.relative_to(root)}:{call.lineno}")
    return found


def test_no_read_of_a_tickets_tasks_picks_the_newest_by_its_own_ordering() -> None:
    assert _own_orderings(SRC) == []


def test_the_scan_sees_a_second_newest_task_read(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "a = ticket.tasks.order_by('-pk').first()\n"
        "b = Task.objects.filter(ticket=ticket).order_by('-created_at').first()\n"
        "c = ticket.tasks.filter(phase='coding').order_by('-pk').values_list('pk', flat=True).first()\n"
        "d = ticket.tasks.aggregate(latest=Max('created_at'))\n"
        "e = ticket.tasks.order_by('pk')\n"
        "f = ticket.transitions.order_by('-pk').first()\n"
        "g = ticket.tasks.order_by('-owns_phase_slot', 'pk').first()\n",
        encoding="utf-8",
    )

    assert _own_orderings(tmp_path) == ["second.py:1", "second.py:2", "second.py:3", "second.py:4"]
