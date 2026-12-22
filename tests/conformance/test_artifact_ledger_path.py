"""The database importer and its diagnostic view share one quarantine ledger path."""

import ast

from tests.conformance._src_tree import REPO_ROOT, parsed_file, python_files


def test_one_source_module_defines_the_bad_artifacts_filename() -> None:
    source = REPO_ROOT / "src"
    filename = "bad_artifacts.json"
    owners = {
        path.relative_to(source).as_posix()
        for path in python_files(source)
        if filename in path.read_text()
        and any(isinstance(node, ast.Constant) and node.value == filename for node in ast.walk(parsed_file(path)))
    }
    assert owners == {"teatree/utils/bad_artifacts.py"}
