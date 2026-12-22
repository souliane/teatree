"""The factory's figures, their one status count and the status line's sign-in each have one home.

The figures are built in ``teatree.core.factory_figures`` and read as one row, so the MCP tool, ``t3 worker status
--json`` and the status line can never show different numbers; the grouped task count lives on ``TaskQuerySet``; and the
sign-in recipe lives in ``hooks/scripts/mcp_sign_in_header.sh``, which the MCP entry's ``headersHelper`` and the status
line both run.
"""

import ast
import json
from pathlib import Path

from tests.conformance._src_tree import REPO_ROOT, SRC_DIR, src_modules

FIGURES_HOME = "core/factory_figures.py"
STATUS_COUNT_HOME = "core/managers.py"
FIGURE_KEYS = frozenset(
    {
        "seats_busy",
        "seats_total",
        "seats_bound",
        "memory_used_gib",
        "memory_total_gib",
        "disk_used_gib",
        "disk_total_gib",
    }
)
SIGN_IN_HELPER = "hooks/scripts/mcp_sign_in_header.sh"
SIGN_IN_RECIPE = "print-identity-token"
RECIPE_ROOTS = (".mcp.json", ".claude-plugin", "hooks", "src")


def figure_keys_named_in(tree: ast.Module) -> set[str]:
    named = {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)}
    named |= {
        node.target.id
        for node in ast.walk(tree)
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
    }
    return FIGURE_KEYS & named


def groups_task_rows_by_status(tree: ast.Module) -> bool:
    """Whether *tree* holds the ``….values("status").annotate(…)`` chain that counts rows per status."""
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "annotate"):
            continue
        grouped = node.func.value
        if (
            isinstance(grouped, ast.Call)
            and isinstance(grouped.func, ast.Attribute)
            and grouped.func.attr == "values"
            and any(isinstance(arg, ast.Constant) and arg.value == "status" for arg in grouped.args)
        ):
            return True
    return False


def headers_helpers_off_the_shared_helper(servers: dict[str, dict[str, str]]) -> list[str]:
    return sorted(
        name
        for name, entry in servers.items()
        if "headersHelper" in entry and SIGN_IN_HELPER.rsplit("/", 1)[-1] not in entry["headersHelper"]
    )


def files_carrying(text: str, roots: tuple[str, ...], *, base: Path = REPO_ROOT) -> set[str]:
    found: set[str] = set()
    for root in roots:
        target = base / root
        for path in [target] if target.is_file() else sorted(target.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts and text in path.read_text(errors="ignore"):
                found.add(path.relative_to(base).as_posix())
    return found


class TestTheFiguresHaveOneHome:
    def test_the_home_names_every_figure_key_so_the_walk_is_reading_the_real_tree(self) -> None:
        homes = {path.relative_to(SRC_DIR).as_posix(): tree for path, tree in src_modules()}

        assert figure_keys_named_in(homes[FIGURES_HOME]) == FIGURE_KEYS

    def test_no_other_module_defines_a_figure_key(self) -> None:
        stray = {
            path.relative_to(SRC_DIR).as_posix(): sorted(named)
            for path, tree in src_modules()
            if path.relative_to(SRC_DIR).as_posix() != FIGURES_HOME and (named := figure_keys_named_in(tree))
        }

        assert stray == {}, "a figure key outside teatree.core.factory_figures — read the published row instead"

    def test_the_walk_catches_a_planted_second_definition(self) -> None:
        planted = ast.parse('figures = {"seats_busy": 1}\nclass Shape:\n    memory_used_gib: float\n')

        assert figure_keys_named_in(planted) == {"seats_busy", "memory_used_gib"}


class TestTheGroupedStatusCountHasOneHome:
    def test_only_the_task_queryset_groups_rows_by_status(self) -> None:
        groupers = sorted(
            path.relative_to(SRC_DIR).as_posix() for path, tree in src_modules() if groups_task_rows_by_status(tree)
        )

        assert groupers == [STATUS_COUNT_HOME]

    def test_the_walk_catches_a_planted_second_count(self) -> None:
        planted = ast.parse('rows = Task.objects.filter(x=1).values("status").annotate(total=Count("pk"))\n')

        assert groups_task_rows_by_status(planted)


class TestTheStatusLineAndTheMcpEntryShareOneSignIn:
    def test_the_recipe_is_in_the_helper_and_nowhere_else_a_config_or_script_could_carry_it(self) -> None:
        assert files_carrying(SIGN_IN_RECIPE, RECIPE_ROOTS) == {SIGN_IN_HELPER}

    def test_the_status_line_calls_the_factory_through_the_one_transport(self) -> None:
        transport = (REPO_ROOT / "scripts" / "hooks" / "factory_mcp_client.py").read_text(encoding="utf-8")
        status = (REPO_ROOT / "hooks" / "scripts" / "statusline_factory.sh").read_text(encoding="utf-8")

        assert "mcp_sign_in_header.sh" in transport
        assert "factory_mcp_client.py" in status
        assert "tools/call" not in status
        assert "Authorization" not in status

    def test_only_the_shared_client_reads_the_active_plugin_endpoint(self) -> None:
        assert files_carrying("CLAUDE_PLUGIN_OPTION_MCP_URL", ("hooks", "scripts")) == {
            "scripts/hooks/factory_mcp_client.py"
        }

    def test_every_headers_helper_in_the_mcp_config_runs_that_helper(self) -> None:
        servers = json.loads((REPO_ROOT / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]

        assert headers_helpers_off_the_shared_helper(servers) == []

    def test_a_headers_helper_that_runs_another_helper_is_caught(self) -> None:
        servers = {
            "shared": {"headersHelper": 'bash "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/mcp_sign_in_header.sh"'},
            "other": {"headersHelper": "my-own-token-script"},
            "stdio": {"command": "t3"},
        }

        assert headers_helpers_off_the_shared_helper(servers) == ["other"]

    def test_the_scan_catches_a_second_copy_of_the_recipe(self, tmp_path: Path) -> None:
        (tmp_path / "hooks").mkdir()
        (tmp_path / "hooks" / "other.sh").write_text("gcloud auth print-identity-token\n", encoding="utf-8")

        assert files_carrying(SIGN_IN_RECIPE, ("hooks",), base=tmp_path) == {"hooks/other.sh"}
