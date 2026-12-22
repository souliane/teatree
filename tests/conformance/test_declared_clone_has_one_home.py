"""Finding or making the clone of a repository an overlay declares is decided in ``clone_provision`` only."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_modules

HOME = "core/worktree/clone_provision.py"
SKILL_SOURCES = "core/skill_sources.py"
FLEET_CLAIM = "core/fleet/wire.py"


def _modules_calling(name: str) -> set[str]:
    return {
        str(path.relative_to(SRC_DIR))
        for path, tree in parsed_modules(SRC_DIR)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == name)
            or (isinstance(node.func, ast.Attribute) and node.func.attr == name)
        )
    }


def test_only_the_home_clones_from_a_remote_besides_the_skill_sources_and_the_fleet_claim() -> None:
    assert _modules_calling("clone_or_refuse") == {HOME, SKILL_SOURCES, FLEET_CLAIM}


def test_a_declared_name_is_checked_against_its_project_in_the_home_only() -> None:
    assert _modules_calling("is_checkout_of") == {HOME, "core/worktree/clone_paths.py"}
    assert _modules_calling("ensure_clone_or_refuse") == {HOME, "core/worktree/clone_paths.py"}
