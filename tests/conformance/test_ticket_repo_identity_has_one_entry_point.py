"""A ticket's repo identity is built by one entry point, so every caller spells a repository the same way."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
_RESOLVER = "repo_project_paths_for_ticket"
_LOADER_AND_REGISTRY = {"teatree/core/overlay_loader.py", "teatree/core/model_registries.py"}


def _naming(root: Path) -> set[str]:
    """The modules that name the ticket's project-path resolver instead of ``project_repo_identity_for_ticket``."""
    return {
        str(path.relative_to(root))
        for path in python_files(root)
        if _RESOLVER
        in {
            getattr(node, field, None)
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            for field in ("id", "attr", "name")
        }
    }


def test_only_the_loader_and_the_registry_name_the_tickets_project_paths() -> None:
    assert _naming(SRC) == _LOADER_AND_REGISTRY


def test_the_scan_sees_a_second_caller(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "from teatree.core.overlay_loader import repo_project_paths_for_ticket\n", encoding="utf-8"
    )

    assert _naming(tmp_path) == {"second.py"}
