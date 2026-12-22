"""Teatree's installed-skills folder is named in one module; only the skill roots and the source installer use it."""

import ast

from tests.conformance._src_tree import package_modules

HOME = "skill_support/installed_folder.py"
ROOTS = "skill_support/index.py"
INSTALLER = "core/skill_sources.py"


def _naming_the_folder(trees: dict[str, ast.Module]) -> set[str]:
    return {
        path
        for path, tree in trees.items()
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and node.value == "teatree-skills"
    }


def _calling_the_folder(trees: dict[str, ast.Module]) -> set[str]:
    return {
        path
        for path, tree in trees.items()
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == "installed_skills_root")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "installed_skills_root")
        )
    }


def test_one_module_names_the_folder_and_only_it_the_skill_roots_and_the_source_installer_use_it() -> None:
    trees = package_modules()

    assert _naming_the_folder(trees) == {HOME}
    assert _calling_the_folder(trees) == {HOME, ROOTS, INSTALLER}


def test_the_scan_sees_a_second_name_and_a_second_writer() -> None:
    planted = {
        "a.py": ast.parse('ROOT = home / "teatree-skills"'),
        "b.py": ast.parse("target = index.installed_skills_root() / name"),
    }

    assert (_naming_the_folder(planted), _calling_the_folder(planted)) == ({"a.py"}, {"b.py"})
