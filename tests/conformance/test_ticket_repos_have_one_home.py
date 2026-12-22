"""The repositories of a ticket have one home, and the project of its issue never stands in for them."""

import ast
import re
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
HOME = "core/intake/ticket_repos.py"

# A file here records a repository from a fact of its own: a merge request, a checkout, a scheduled batch.
REPOS_WRITERS = frozenset(
    {
        HOME,
        "core/models/ticket.py",
        "backends/gitlab/sync_prs.py",
        "core/intake/auto_ticket.py",
        "loop/scanners/docs_refresh.py",
        "merge_gates/renovate_fix.py",
    }
)
TICKET_WRITES = frozenset({"create", "get_or_create", "update_or_create", "update"})
NOT_A_TICKET = frozenset({"core/intake/e2e_workitem.py"})

ISSUE_PROJECT = re.compile(r"\b(issue_project|issue_slug|issue_url_slug|_issue_url_slug)\b")
# ``ref`` is the issue only where the module reads one; elsewhere it names a merge request.
ISSUE_REF_PROJECT = re.compile(r"\bref\.slug\b")
REMOTE_PROJECT = re.compile(r"\b(remote_slug|slug_from_remote|checkout\.slug|row_slugs|repo_path)\b")


def _modules() -> list[tuple[str, ast.AST]]:
    return [(name, ast.parse(source)) for name, source in _sources()]


def _sources() -> list[tuple[str, str]]:
    return [
        (path.relative_to(SRC).as_posix(), path.read_text(encoding="utf-8"))
        for path in python_files(SRC)
        if "migrations" not in path.parts
    ]


def _names_the_issue_project(source: str, comparison: str) -> bool:
    return bool(ISSUE_PROJECT.search(comparison) or ("IssueRef" in source and ISSUE_REF_PROJECT.search(comparison)))


def _calls(tree: ast.AST, name: str) -> bool:
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == name
        for node in ast.walk(tree)
    )


def _sets_repos(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
        if isinstance(node, ast.Assign | ast.AugAssign | ast.AnnAssign) and any(
            isinstance(target, ast.Attribute) and target.attr == "repos" for target in targets
        ):
            return True
        if isinstance(node, ast.keyword) and node.arg == "also_set" and "repos" in ast.unparse(node.value):
            return True
        if isinstance(node, ast.Call) and _builds_a_ticket(node) and _passes_repos(node):
            return True
    return False


def _builds_a_ticket(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id == "Ticket"
    if not (isinstance(func, ast.Attribute) and func.attr in TICKET_WRITES):
        return False
    return any(isinstance(node, ast.Name) and node.id == "Ticket" for node in ast.walk(func.value))


def _passes_repos(call: ast.Call) -> bool:
    for keyword in call.keywords:
        if keyword.arg == "repos":
            return True
        if keyword.arg == "defaults" and isinstance(keyword.value, ast.Dict):
            keys = (key.value for key in keyword.value.keys if isinstance(key, ast.Constant))
            if "repos" in keys:
                return True
    return False


def test_only_the_home_asks_the_overlay_which_repositories_an_issue_hints() -> None:
    callers = {name for name, tree in _modules() if _calls(tree, "get_issue_repos")}

    assert callers == {HOME}


def test_dispatch_resolves_the_source_clone_through_the_ticket_own_clone_reader() -> None:
    tree = ast.parse((SRC / "core/worktree/clone_paths.py").read_text(encoding="utf-8"))
    dispatch = next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "dispatch_detection_root"
    )
    calls = {ast.unparse(node.func) for node in ast.walk(dispatch) if isinstance(node, ast.Call)}

    assert "OwnRepoCheckout(ticket).clone" in calls
    assert "find_clone_path" not in calls
    assert not _calls(tree, "get_workspace_repos")


def test_dispatch_and_intake_share_the_recorded_name_reader() -> None:
    for module, consumer in (
        (HOME, "of"),
        (HOME, "plan_must_name_repos"),
        (HOME, "_new_names"),
        (HOME, "add_repos"),
        (HOME, "record_ticket_repos"),
        ("core/worktree/clone_paths.py", "_expected_dispatch_repos"),
    ):
        tree = ast.parse((SRC / module).read_text(encoding="utf-8"))
        reader = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == consumer)
        assert any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "recorded_repo_names"
            for node in ast.walk(reader)
        ), module
        assert not any(
            isinstance(node, ast.Attribute) and node.attr == "repos" and isinstance(node.ctx, ast.Load)
            for node in ast.walk(reader)
        ), module


def test_dispatch_checks_worktrees_and_clones_against_one_project_resolver() -> None:
    tree = ast.parse((SRC / "core/worktree/clone_paths.py").read_text(encoding="utf-8"))
    readers = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and any(
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == "_expected_dispatch_repos"
            for call in ast.walk(node)
        )
    }
    assert readers == {"dispatch_worktree_root", "clone"}


def test_dispatch_and_provision_lookup_declared_clone_names_through_project_identity() -> None:
    tree = ast.parse((SRC / "core/worktree/clone_paths.py").read_text(encoding="utf-8"))
    for name in ("clone", "ensure_declared_clone"):
        reader = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == name)
        assert _calls(reader, "declared_names"), name
        assert not any(isinstance(node, ast.Attribute) and node.attr == "project_paths" for node in ast.walk(reader))


def test_the_repositories_of_a_ticket_are_written_only_by_the_home_and_the_recorders_of_a_fact() -> None:
    writers = {name for name, tree in _modules() if _sets_repos(tree)} - NOT_A_TICKET

    assert writers == REPOS_WRITERS


def test_no_module_compares_the_project_of_a_remote_with_the_project_of_the_issue() -> None:
    comparing = sorted(
        f"{name}:{node.lineno}"
        for name, source in _sources()
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Compare)
        and _names_the_issue_project(source, text := ast.unparse(node))
        and REMOTE_PROJECT.search(text)
    )

    assert comparing == []
