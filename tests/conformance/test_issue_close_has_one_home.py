"""Closing a forge issue has one home, `close_with_rationale`: no other path skips its guard, scrub and delivery check."""

import ast

from tests.conformance._src_tree import REPO_ROOT, python_files

SRC_ROOT = REPO_ROOT / "src"
CLOSE_HOME = "teatree/core/issue_hygiene.py:close_with_rationale"
BACKENDS = "teatree/backends/"


class _CloseSites(ast.NodeVisitor):
    def __init__(self) -> None:
        self.owner = "<module>"
        self.found: list[str] = []

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        outer, self.owner = self.owner, node.name
        self.generic_visit(node)
        self.owner = outer

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.visit_FunctionDef(node)

    def visit_Call(self, node: ast.Call) -> None:
        match node.func:
            case ast.Attribute(attr="close_issue") | ast.Name(id="close_issue"):
                self.found.append(self.owner)
        self.generic_visit(node)


def _close_sites(tree: ast.Module) -> list[str]:
    sites = _CloseSites()
    sites.visit(tree)
    return sites.found


def test_only_close_with_rationale_closes_an_issue_outside_the_backends() -> None:
    found = {
        f"{relative}:{owner}"
        for path in python_files(SRC_ROOT)
        if "close_issue" in (source := path.read_text(encoding="utf-8"))
        and not (relative := path.relative_to(SRC_ROOT).as_posix()).startswith(BACKENDS)
        for owner in _close_sites(ast.parse(source, filename=str(path)))
    }

    assert found == {CLOSE_HOME}


def test_the_pin_sees_a_method_call_a_bare_call_and_a_call_in_an_async_function() -> None:
    planted = ast.parse(
        "def sweep(host):\n"
        "    host.close_issue(issue_url=u, reason=r)\n"
        "close_issue(client, url)\n"
        "async def later(host):\n"
        "    host.close_issue(issue_url=u, reason=r)\n"
        "def other(host):\n"
        "    host.reopen_issue(issue_url=u)\n"
    )

    assert _close_sites(planted) == ["sweep", "<module>", "later"]
