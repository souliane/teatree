import ast

from tests.conformance._src_tree import every_src_module


def test_git_replacement_flag_has_one_definition() -> None:
    sites = [
        path
        for path, tree in every_src_module()
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and node.value == "--no-replace-objects"
    ]

    assert sites == ["teatree/utils/git_containment/argv.py"]


def test_commit_object_reader_uses_the_shared_replacement_flag() -> None:
    tree = dict(every_src_module())["teatree/hooks/commit_objects.py"]
    assert any(
        isinstance(node, ast.ImportFrom)
        and node.module == "teatree.utils.git_containment.argv"
        and any(alias.name == "NO_REPLACE" for alias in node.names)
        for node in tree.body
    )
    assert any(isinstance(node, ast.Name) and node.id == "NO_REPLACE" for node in ast.walk(tree))
