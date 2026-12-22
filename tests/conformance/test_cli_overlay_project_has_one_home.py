"""The overlay project a CLI command runs comes from ``cli/overlay.py:installed_overlay``, never from the cwd."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_modules

CLI_DIR = SRC_DIR / "cli"
RESOLVERS = frozenset({"_active_overlay_entry", "discover_active_overlay", "_find_project_root"})
# every other reader only prints, names or describes the project; none runs code from it
READERS = {
    "cli/overlay.py:installed_overlay": {"_active_overlay_entry"},
    "cli/review/request.py:_active_project": {"_active_overlay_entry", "_find_project_root"},
    "cli/agent.py:agent": {"discover_active_overlay", "_find_project_root"},
    "cli/overlay.py:overlay_agent": {"_find_project_root"},
    "cli/config.py:write_skill_cache": {"discover_active_overlay"},
    "cli/doctor/service.py:show_info": {"discover_active_overlay"},
}


class _ResolverReaders(ast.NodeVisitor):
    def __init__(self, module: str) -> None:
        self.module = module
        self.functions: list[str] = ["<module>"]
        self.found: dict[str, set[str]] = {}

    def _note(self, name: str) -> None:
        if name in RESOLVERS:
            self.found.setdefault(f"{self.module}:{self.functions[-1]}", set()).add(name)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.functions.append(node.name)
        self.generic_visit(node)
        self.functions.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.visit_FunctionDef(node)

    def visit_Name(self, node: ast.Name) -> None:
        self._note(node.id)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self._note(node.attr)
        self.generic_visit(node)

    def visit_alias(self, node: ast.alias) -> None:
        self._note(node.name)


def _readers() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for path, tree in parsed_modules(CLI_DIR):
        visitor = _ResolverReaders(str(path.relative_to(SRC_DIR)))
        visitor.visit(tree)
        found |= visitor.found
    return found


def test_only_the_home_resolves_the_project_a_command_runs_and_the_rest_only_describe_it() -> None:
    assert _readers() == READERS


def test_the_commands_that_run_an_overlay_project_take_it_from_the_home() -> None:
    importers = {
        str(path.relative_to(SRC_DIR))
        for path, tree in parsed_modules(CLI_DIR)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "teatree.cli.overlay"
        for alias in node.names
        if alias.name == "installed_overlay"
    }
    assert {"cli/task_alias.py", "cli/recover.py", "cli/tools.py"} <= importers
