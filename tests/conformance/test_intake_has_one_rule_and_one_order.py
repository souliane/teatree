"""Intake has one rule (assignment, in ``factory_admission``) and one order (the board, in ``queue_order``).

A second author, label or date rule in an intake module, or a second ordering of its candidates, fails here.
"""

import ast
import sys
from pathlib import Path

import pytest

import teatree

ROOT = Path(teatree.__file__).parent
SCANNER_MODULES = (
    "loop/scanners/issue_intake.py",
    "loop/scanners/issue_intake_discovery.py",
    "loop/scanners/issue_intake_walk.py",
)
DECISION_MODULES = ("core/intake/factory_admission.py", "core/intake/queue_order.py")
INTAKE_MODULES = (*SCANNER_MODULES, *DECISION_MODULES)
AUTHOR_NAMES = {
    "author_trust",
    "trusted_handles",
    "effective_trusted_issue_authors",
    "user_identity_aliases",
    "trusted_issue_authors",
    "list_authored_issues",
    "is_nit_issue",
}
LABEL_NAMES = {"list_labeled_issues"}
ORDERING_CALLS = {"sorted", "sort", "min", "max", "nsmallest", "nlargest"}


def _identifiers(tree: ast.Module) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name | ast.Attribute | ast.keyword | ast.arg):
            name = getattr(node, "id", None) or getattr(node, "attr", None) or getattr(node, "arg", None)
            found.append((node.lineno if hasattr(node, "lineno") else 0, str(name)))
        elif isinstance(node, ast.ImportFrom | ast.Import):
            module = getattr(node, "module", "") or ""
            found.extend((node.lineno, part) for alias in node.names for part in (module, alias.name))
    return found


def _barred(tree: ast.Module, names: set[str]) -> list[int]:
    return [line for line, name in _identifiers(tree) if name.rsplit(".", 1)[-1] in names]


def _orderings(tree: ast.Module) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (getattr(node.func, "id", None) or getattr(node.func, "attr", None)) in ORDERING_CALLS
    ]


def test_no_intake_module_asks_who_filed_an_issue_and_no_scanner_module_what_label_it_carries() -> None:
    found = [
        f"{rel}:{line}"
        for rel in INTAKE_MODULES
        for line in _barred(
            ast.parse((ROOT / rel).read_text(encoding="utf-8")),
            AUTHOR_NAMES | (set() if rel in DECISION_MODULES else LABEL_NAMES),
        )
    ]

    assert found == []


def test_only_the_queue_order_module_orders_the_candidates() -> None:
    found = [
        f"{rel}:{line}"
        for rel in SCANNER_MODULES
        for line in _orderings(ast.parse((ROOT / rel).read_text(encoding="utf-8")))
    ]

    assert found == []
    assert _orderings(ast.parse((ROOT / "core/intake/queue_order.py").read_text(encoding="utf-8")))


def test_the_pins_see_a_second_rule_and_a_second_order() -> None:
    planted = ast.parse(
        "from teatree.core.review.author_trust import trusted_handles\n"
        "def candidates(issues, settings):\n"
        "    host.list_authored_issues(author=settings.user_identity_aliases[0])\n"
        "    return sorted(issues, key=lambda i: i['created_at'])\n"
    )

    assert _barred(planted, AUTHOR_NAMES) == [1, 1, 3, 3]
    assert _orderings(planted) == [4]


ORDER_CALLERS = {
    "backends/gitlab/assignment_board.py": "issue_order_fields",
    "backends/gitlab/sync_issues.py": "issue_due_date_fields",
    "core/admission_priority.py": "waiting_board_order",
    "loop/persistence.py": "issue_order_fields",
    "loop/scanners/issue_intake_discovery.py": "in_board_order",
}


_ORDER_FIELDS = {"BOARD_POSITION", "DUE_DATE", "BOARD_RANK_KEY", "board_position", "due_date", "board_rank"}
_DJANGO_ORDER_CALLS = {"order_by", "asc", "desc", "OrderBy"}


def _reads_order_field(node: ast.AST, aliases: set[str]) -> bool:
    return any(
        (isinstance(leaf, ast.Name) and leaf.id in aliases)
        or (isinstance(leaf, ast.Attribute) and leaf.attr in _ORDER_FIELDS)
        or (
            isinstance(leaf, ast.Constant)
            and isinstance(leaf.value, str)
            and not _ORDER_FIELDS.isdisjoint(leaf.value.lstrip("-").split("__"))
        )
        for leaf in ast.walk(node)
    )


def _field_aliases(tree: ast.Module) -> set[str]:
    aliases = _ORDER_FIELDS | {
        alias.asname
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.asname and alias.name in _ORDER_FIELDS
    }
    assignments = [
        (name.id, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign | ast.AnnAssign | ast.NamedExpr) and node.value is not None
        for name in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(name, ast.Name)
    ]
    while extra := {name for name, value in assignments if name not in aliases and _reads_order_field(value, aliases)}:
        aliases.update(extra)
    return aliases


def _independent_django_orderings(tree: ast.Module, calls: list[ast.Call]) -> list[int]:
    aliases = _field_aliases(tree)
    return [
        call.lineno
        for call in calls
        if (getattr(call.func, "attr", "") or getattr(call.func, "id", "")) in _DJANGO_ORDER_CALLS
        and _reads_order_field(call, aliases)
    ]


def test_gitlab_intake_and_sync_enter_the_same_assignment_snapshot() -> None:
    for module in ("backends/gitlab/sync_issues.py", "loop/scanners/issue_intake_discovery.py"):
        tree = ast.parse((ROOT / module).read_text(encoding="utf-8"))
        calls = {ast.unparse(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
        assert {"AssignmentBoard.for_projects", "board.read"} <= calls, module
        if module.endswith("sync_issues.py"):
            assert not any(name.endswith(".list_assigned_issues") for name in calls), module


def test_gitlab_issue_url_readers_use_the_canonical_parser() -> None:
    readers = (
        "backends/gitlab/assignment_board.py",
        "backends/gitlab/issue_notes.py",
        "backends/gitlab/issue_ops.py",
        "backends/gitlab/subissues.py",
        "backends/gitlab/sync_prs.py",
        "ticket_intake/factory_presence.py",
        "utils/url_slug.py",
    )
    for reader in readers:
        module = ROOT / reader
        tree = ast.parse(module.read_text(encoding="utf-8"))
        assert any(
            ast.unparse(node.func) == "GitLabIssuePath.parse" for node in ast.walk(tree) if isinstance(node, ast.Call)
        ), module.name
        grammar = [
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and r"\d" in node.value
            and "work_items" in node.value
        ]
        assert len(grammar) == (1 if reader == "utils/url_slug.py" else 0), module.name


def test_sync_and_admission_use_the_board_order_home() -> None:
    for module, rule in ORDER_CALLERS.items():
        tree = ast.parse((ROOT / module).read_text(encoding="utf-8"))
        names = {
            alias.asname or alias.name: alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == "teatree.core.intake.queue_order"
            for alias in node.names
        }
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
        assert any(isinstance(call.func, ast.Name) and names.get(call.func.id) == rule for call in calls), module
        assert not _orderings(tree), module
        assert not any(
            isinstance(node, ast.Constant) and isinstance(node.value, str) and "board_position" in node.value
            for node in ast.walk(tree)
        ), module
        assert not _independent_django_orderings(tree, calls), module


@pytest.mark.parametrize(
    "extra_order",
    [
        (
            "\nfrom teatree.core.intake.queue_order import BOARD_POSITION\n"
            "other = sorted(tasks, key=lambda row: row[BOARD_POSITION])\n"
        ),
        '\nother = tasks.order_by("ticket__extra__due_date")\n',
        "\nfrom teatree.core.intake.queue_order import DUE_DATE as due\nkeys = (due,)\nother = tasks.order_by(*keys)\n",
    ],
)
def test_admission_pin_rejects_an_unused_import_and_an_independent_sort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra_order: str
) -> None:
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    for module in ORDER_CALLERS:
        target = tmp_path / module
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text((Path(teatree.__file__).parent / module).read_text())
    target = tmp_path / "core/admission_priority.py"
    source = target.read_text()
    for planted in (
        source.replace("*waiting_board_order(", "*tuple("),
        source + extra_order,
    ):
        target.write_text(planted)
        with pytest.raises(AssertionError, match=r"core/admission_priority\.py"):
            test_sync_and_admission_use_the_board_order_home()
