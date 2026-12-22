"""The coordinator tasks of a conversation are selected in one place: ``ThreadBinding.conversation_coordinators``.

The Slack origin they are matched on is spelled once, in ``_recorded_in_thread``, which that selector and ``bound_tasks`` share.
"""

import ast
from pathlib import Path

import pytest

from tests._coordinating_phase_kit import filters_on_the_coordinating_phase

REPO = Path(__file__).resolve().parents[2]
ROOTS = (REPO / "src",)
ORIGIN_LOOKUPS = frozenset({"slack_origin__channel", "slack_origin__slack_ts"})
BINDING_LOOKUPS = frozenset({"ticket__slack_threads__channel", "ticket__slack_threads__thread_ts"})
HOME = ("thread_binding.py", "_recorded_in_thread")
SELECTOR = ("thread_binding.py", "conversation_coordinators")
#: Readers of a task's Slack origin that answer another question than "the coordinator tasks of this conversation".
OTHER_QUESTIONS = frozenset(
    {
        ("coordinator_actions.py", "_queue_task"),
        ("managers_admission.py", "_coordinating_seat_free"),
    }
)


def _owners(tree: ast.AST, function: str = "", owner: dict[int, str] | None = None) -> dict[int, str]:
    owner = {} if owner is None else owner
    for node in ast.iter_child_nodes(tree):
        name = node.name if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) else function
        owner[id(node)] = name
        _owners(node, name, owner)
    return owner


def _receiver_calls(call: ast.Call) -> set[str]:
    names, node = set(), call.func
    while isinstance(node, ast.Attribute | ast.Call):
        if isinstance(node, ast.Call):
            node = node.func
            continue
        names.add(node.attr)
        node = node.value
    return names


def _coordinators_through_a_binding(call: ast.Call) -> bool:
    filters_coordinators = any(filters_on_the_coordinating_phase(keyword) for keyword in call.keywords)
    attribute = call.func.attr if isinstance(call.func, ast.Attribute) else ""
    through_a_binding = bool({"bound_tasks", "tasks"} & _receiver_calls(call)) or bool(
        {keyword.arg for keyword in call.keywords} & BINDING_LOOKUPS
    )
    selects = attribute == "filter" and filters_coordinators
    keeps_the_others = attribute == "exclude" and "bound_tasks" in _receiver_calls(call) and not filters_coordinators
    return (selects and through_a_binding) or keeps_the_others


def _names(call: ast.Call) -> str:
    return call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")


def _split_selector(function: ast.AST) -> list[int]:
    """The lines where one function takes a binding's tasks in one statement and narrows to coordinators in another."""
    calls = [node for node in ast.walk(function) if isinstance(node, ast.Call)]
    takes_binding_tasks = any(_names(call) in {"bound_tasks", "tasks"} for call in calls)
    return [
        call.lineno
        for call in calls
        if takes_binding_tasks
        and _names(call) == "filter"
        and any(filters_on_the_coordinating_phase(keyword) for keyword in call.keywords)
    ]


def _second_selectors(roots: tuple[Path, ...]) -> list[str]:
    found = []
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            owner = _owners(tree)
            for function in ast.walk(tree):
                if (
                    isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
                    and (path.name, function.name) != SELECTOR
                ):
                    found += [f"{path.name}:{line}" for line in _split_selector(function)]
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                where = (path.name, owner.get(id(node), ""))
                if _coordinators_through_a_binding(node) or (
                    {keyword.arg for keyword in node.keywords} & ORIGIN_LOOKUPS
                    and where
                    not in {
                        HOME,
                        *OTHER_QUESTIONS,
                    }
                ):
                    found.append(f"{path.name}:{node.lineno}")
    return list(dict.fromkeys(found))


def test_no_second_selector_of_a_conversations_coordinator_tasks() -> None:
    assert _second_selectors(ROOTS) == []


def test_the_scan_sees_a_binding_selector_and_an_origin_selector(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        "def halt():\n"
        "    ThreadBinding.bound_tasks(overlay=o, channel=c).filter(phase=COORDINATING_PHASE)\n"
        "    Task.objects.filter(slack_origin__channel=c)\n",
        encoding="utf-8",
    )

    assert _second_selectors((tmp_path,)) == ["planted.py:2", "planted.py:3"]


@pytest.mark.parametrize(
    "phase",
    ['phase="coordinating"', "phase=phases.COORDINATING_PHASE", 'phase__in=["answering", COORDINATING_PHASE]'],
    ids=["the-literal", "an-attribute", "a-phase-list"],
)
def test_the_scan_sees_a_binding_selector_however_the_phase_is_spelled(tmp_path: Path, phase: str) -> None:
    (tmp_path / "planted.py").write_text(f"ThreadBinding.bound_tasks(overlay=o).filter({phase})\n", encoding="utf-8")

    assert _second_selectors((tmp_path,)) == ["planted.py:1"]


def test_the_scan_sees_a_selector_through_the_ticket_bindings(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        "Task.objects.filter(phase=COORDINATING_PHASE, ticket__slack_threads__channel=c)\n", encoding="utf-8"
    )

    assert _second_selectors((tmp_path,)) == ["planted.py:1"]


def test_the_scan_sees_a_selector_split_over_two_statements(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        "def halt():\n"
        "    tasks = ThreadBinding.bound_tasks(overlay=o, channel=c)\n"
        "    return tasks.filter(phase=COORDINATING_PHASE)\n",
        encoding="utf-8",
    )

    assert _second_selectors((tmp_path,)) == ["planted.py:3"]


def test_the_scan_sees_an_exclude_on_a_binding_and_lets_the_home_selector_through(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        "ThreadBinding.bound_tasks(overlay=o).exclude(phase='answering')\n", encoding="utf-8"
    )
    (tmp_path / "thread_binding.py").write_text(
        "def conversation_coordinators():\n"
        "    bound = ThreadBinding.bound_tasks(overlay=o).values('pk')\n"
        "    return Task.objects.filter(pk__in=bound, phase=COORDINATING_PHASE)\n",
        encoding="utf-8",
    )

    assert _second_selectors((tmp_path,)) == ["planted.py:1"]
