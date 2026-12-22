"""Fitness function: imports run one way, from the hook router to the modules it runs.

``hooks/scripts/hook_router.py`` imports every handler; the handlers' modules in ``hooks/scripts`` and the pure
leaves under ``src/teatree/hooks/`` never import it back. A back-edge would mean a gate that needs the table naming
all gates, and an import cycle in a process that starts on every tool call. ``hook_router`` lives outside ``src/``,
so tach does not see the edge.

:class:`TestNothingImportsTheRouter` reads every module on both sides. :class:`TestCheckerIsAntiVacuous` plants a
back-edge in each form and proves the same checker flags it, and a clean leaf to prove it does not over-flag.
"""

import ast
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HOOKS_LEAF_DIR = _REPO_ROOT / "src" / "teatree" / "hooks"
_HOOK_SCRIPTS_DIR = _REPO_ROOT / "hooks" / "scripts"

# The forbidden back-edge target. Both the bare module (the router runs as a
# script with ``hooks/scripts`` on sys.path) and the dotted subprocess form
# (``hooks.scripts.hook_router``) are back-edges.
_ROUTER_NAMES = {"hook_router", "hooks.scripts.hook_router"}


def _imports_router(source: str, *, filename: str = "<leaf>") -> bool:
    """Whether *source* imports ``hook_router`` in any form (top-level or lazy).

    ``ast.walk`` reaches function-body imports too, so a lazy
    ``from hook_router import …`` inside a handler is caught, not just a
    top-level import.
    """
    tree = ast.parse(source, filename=filename)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in _ROUTER_NAMES:
            return True
        from_package = isinstance(node, ast.ImportFrom) and node.module == "hooks.scripts"
        if from_package and any(alias.name == "hook_router" for alias in node.names):
            return True
        if isinstance(node, ast.Import) and any(alias.name in _ROUTER_NAMES for alias in node.names):
            return True
    return False


def _modules(folder: Path) -> list[Path]:
    return sorted(path for path in folder.rglob("*.py") if path.name != "hook_router.py")


class TestNothingImportsTheRouter:
    @pytest.mark.parametrize("folder", [_HOOKS_LEAF_DIR, _HOOK_SCRIPTS_DIR], ids=["leaves", "hook-modules"])
    def test_no_module_the_router_runs_imports_it_back(self, folder: Path) -> None:
        modules = _modules(folder)
        assert modules, f"no module found under {folder} — the check would be vacuous"

        offenders = [p.name for p in modules if _imports_router(p.read_text(encoding="utf-8"), filename=p.name)]

        assert not offenders, (
            f"the router imports these modules, never the reverse: {offenders}. Move what they need into a module "
            "both import."
        )


class TestCheckerIsAntiVacuous:
    _CLEAN_LEAF = "from teatree.backends.slack.http import SlackHttpClient\n\n\ndef post() -> None:\n    pass\n"
    _TOPLEVEL_BACK_EDGE = "from hook_router import _helper\n\n\ndef post() -> None:\n    _helper()\n"
    _LAZY_BACK_EDGE = "def post() -> None:\n    from hook_router import _helper  # noqa: PLC0415\n\n    _helper()\n"
    _PACKAGE_BACK_EDGE = "from hooks.scripts import hook_router, state_files\n"
    _DOTTED_BACK_EDGE = "import hooks.scripts.hook_router as r\n\n\ndef post() -> None:\n    r.main()\n"

    def test_flags_top_level_back_edge(self) -> None:
        assert _imports_router(self._TOPLEVEL_BACK_EDGE) is True

    def test_flags_lazy_back_edge(self) -> None:
        assert _imports_router(self._LAZY_BACK_EDGE) is True

    def test_flags_dotted_back_edge(self) -> None:
        assert _imports_router(self._DOTTED_BACK_EDGE) is True

    def test_flags_a_back_edge_through_the_package(self) -> None:
        assert _imports_router(self._PACKAGE_BACK_EDGE) is True

    def test_does_not_flag_clean_leaf(self) -> None:
        assert _imports_router(self._CLEAN_LEAF) is False
