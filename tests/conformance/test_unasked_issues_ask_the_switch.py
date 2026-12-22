"""Every forge issue the code opens is a person's request marked where it is made, or it asks the one setting.

A module that opens an issue is listed here with how its creation is told apart, so a new one fails until it is
classified; the mark is entered only where a person's request is recorded; the write guard refuses any creation the
mark does not cover while the setting is off; every route that opens an item is a kind the guard checks; and only
the one reader names the setting.
"""

import ast
import re
from enum import StrEnum
from pathlib import Path

from teatree.core.issue_writes import issue_origin
from teatree.core.issue_writes.issue_origin import AUTOMATIC_ISSUES_SETTING, CREATING_KINDS
from teatree.forge_writes.routes import GRAPHQL_MUTATIONS, ROUTES
from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files

CREATES = frozenset(
    {
        "create_issue",
        "create_issue_resolving_threads",
        "create_sub_issue",
        "create_or_extend",
        "create_or_extend_by_marker",
        "file_issue",
    }
)
MARKS = frozenset({"asked_by_a_person", "asked_by_the_caller"})
ASKS_THE_SWITCH = "may_open_an_issue"
GUARD = "forge_writes/guard.py"
READER = "core/issue_writes/issue_origin.py"
CREATING_MUTATION = re.compile(r"\b(?:workItemCreate|createWorkItem|createIssue|issueCreate)\b")


class Role(StrEnum):
    #: Passes a creation on; what reaches the forge meets the write guard.
    PASSES_ON = "passes on"
    #: Opens what a person asked for and marks it so.
    ASKED = "asked"
    #: Opens on the factory's own and asks the switch first.
    ASKS = "asks the switch"


CREATORS: dict[str, Role] = {
    "backends/gitlab/client.py": Role.PASSES_ON,
    "backends/gitlab/issue_ops.py": Role.PASSES_ON,
    "backends/gitlab/subissues.py": Role.PASSES_ON,
    "core/issue_hygiene.py": Role.PASSES_ON,
    "core/answering/work_item_filing.py": Role.ASKED,
    "core/management/commands/_create_sub.py": Role.ASKED,
    "mcp/services_forge.py": Role.ASKED,
    "smoke/smoke_stuck_ticket.py": Role.ASKED,
    "smoke/smoke_ticket.py": Role.ASKS,
    "smoke/smoke_trigger.py": Role.ASKS,
    "smoke/smoke_fix_ticket.py": Role.PASSES_ON,
}
#: Where a person's request is recorded: an admin's message, a signed-in caller, an admin's answer, an admin's command.
MARKERS = frozenset(
    {
        "core/issue_writes/issue_origin.py",
        "core/answering/work_item_filing.py",
        "core/management/commands/_create_sub.py",
        "mcp/services_forge.py",
        "ops/management/commands/smoke.py",
        "smoke/smoke_stuck_ticket.py",
    }
)


def _called(tree: ast.Module) -> set[str]:
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            names.add(func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else "")
    return names


def _modules_calling(root: Path, wanted: frozenset[str]) -> set[str]:
    return {
        path.relative_to(root).as_posix()
        for path in python_files(root)
        if "__pycache__" not in path.parts and _called(parsed_file(path)) & wanted
    }


def test_every_module_that_opens_an_issue_is_classified() -> None:
    assert _modules_calling(SRC_DIR, CREATES) == set(CREATORS)


def test_the_mark_is_entered_only_where_a_persons_request_is_recorded() -> None:
    assert _modules_calling(SRC_DIR, MARKS) == MARKERS
    assert {module for module, role in CREATORS.items() if role is Role.ASKED} <= MARKERS


def test_each_creator_of_its_own_asks_the_switch_and_the_guard_refuses_the_rest() -> None:
    asking = {module for module, role in CREATORS.items() if role is Role.ASKS}

    assert {module for module in asking if ASKS_THE_SWITCH not in _called(parsed_file(SRC_DIR / module))} == set()
    assert "unasked_refusal" in _called(parsed_file(SRC_DIR / GUARD))


def test_every_route_that_opens_an_item_is_a_kind_the_guard_checks() -> None:
    opening = {route.kind for routes in ROUTES.values() for route in routes if route.tail == "(?P<collection>issues)"}
    mutations = [name for names in GRAPHQL_MUTATIONS.values() for name in names if CREATING_MUTATION.search(name)]
    texts = [
        f"{path.relative_to(SRC_DIR)}"
        for path in python_files(SRC_DIR)
        if "__pycache__" not in path.parts
        and any(
            isinstance(node, ast.Constant) and isinstance(node.value, str) and CREATING_MUTATION.search(node.value)
            for node in ast.walk(parsed_file(path))
        )
    ]

    assert (opening <= CREATING_KINDS, mutations, texts) == (True, [], [])


def test_the_scan_sees_a_new_creator_and_a_new_mark(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        "with asked_by_a_person('x'):\n    host.create_issue(repo='r', title='t', body='b')\n", encoding="utf-8"
    )

    assert (_modules_calling(tmp_path, CREATES), _modules_calling(tmp_path, MARKS)) == ({"planted.py"}, {"planted.py"})


def _setting_namers(root: Path) -> set[str]:
    return {
        path.relative_to(root).as_posix()
        for path in python_files(root)
        if "__pycache__" not in path.parts
        and any(
            (isinstance(node, ast.Constant) and isinstance(node.value, str) and AUTOMATIC_ISSUES_SETTING in node.value)
            or (isinstance(node, ast.alias) and node.name == "AUTOMATIC_ISSUES_SETTING")
            for node in ast.walk(parsed_file(path))
        )
    }


def test_only_the_one_reader_names_the_automatic_issue_setting(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        f"from {issue_origin.__name__} import AUTOMATIC_ISSUES_SETTING\non = env.get({AUTOMATIC_ISSUES_SETTING!r})\n",
        encoding="utf-8",
    )

    assert (_setting_namers(SRC_DIR), _setting_namers(tmp_path)) == ({READER}, {"planted.py"})
