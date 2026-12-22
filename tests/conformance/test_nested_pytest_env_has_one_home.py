"""One module lists the state of a pytest run that a pytest run it starts leaves behind."""

import ast
from pathlib import Path

from teatree.quality.pytest_resource_contract import COVERAGE_ENV_PREFIXES, OUTER_RUN_STATE
from tests.conformance._src_tree import REPO_ROOT, parsed_file, python_files

HOME = "src/teatree/quality/pytest_resource_contract.py"
HOME_TESTS = "tests/teatree_quality/test_pytest_resource_contract.py"
HOME_TEST_CLASS = "TestNestedPytestEnv"
RUN_STATE_NAMES = OUTER_RUN_STATE | set(COVERAGE_ENV_PREFIXES)
SCANNED_ROOTS = ("src", "tests", "scripts", "hooks")


def _run_state_lists(tree: ast.AST) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, (ast.Tuple, ast.List, ast.Set))
        and len({element.value for element in node.elts if isinstance(element, ast.Constant)} & RUN_STATE_NAMES) > 1
    ]


def _home_test_lines() -> set[int]:
    return {
        line
        for node in parsed_file(REPO_ROOT / HOME_TESTS).body
        if isinstance(node, ast.ClassDef) and node.name == HOME_TEST_CLASS and node.end_lineno is not None
        for line in range(node.lineno, node.end_lineno + 1)
    }


def _builders() -> list[str]:
    skipped = {HOME_TESTS: _home_test_lines()}
    return [
        f"{relative}:{line}"
        for root in SCANNED_ROOTS
        for path in python_files(REPO_ROOT / root)
        if (relative := str(path.relative_to(REPO_ROOT))) != HOME
        for line in _run_state_lists(parsed_file(path))
        if line not in skipped.get(relative, set())
    ]


def test_only_the_home_lists_the_run_state_a_nested_pytest_run_leaves_behind() -> None:
    assert _builders() == []


def test_the_walk_sees_the_list_in_the_home() -> None:
    assert _run_state_lists(parsed_file(REPO_ROOT / HOME))


def test_only_the_home_tests_class_is_skipped_in_its_file() -> None:
    assert _home_test_lines()
    assert max(_home_test_lines()) < len((REPO_ROOT / HOME_TESTS).read_text(encoding="utf-8").splitlines())


def test_the_walk_sees_a_planted_copy_of_the_list() -> None:
    copies = (
        'for name in ("CI_NODE_TOTAL", "PYTEST_ADDOPTS"):\n    env.pop(name, None)\n',
        'env = {k: v for k, v in os.environ.items() if k not in {"PYTEST_CURRENT_TEST", "PYTEST_XDIST_WORKER"}}\n',
        'inherited = [key for key in os.environ if not key.startswith(("COV_CORE_", "COVERAGE_"))]\n',
    )

    assert [_run_state_lists(ast.parse(copy)) for copy in copies] == [[1], [1], [1]]


def test_the_scanned_roots_exist() -> None:
    assert all(Path(REPO_ROOT / root).is_dir() for root in SCANNED_ROOTS)
