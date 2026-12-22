"""Only the browser result reader can report that an end-to-end suite passed."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files


def test_browser_success_has_one_home() -> None:
    reports = []
    for path in python_files(SRC_DIR):
        if "E2E passed." not in path.read_text(encoding="utf-8"):
            continue
        reports.extend(
            path.relative_to(SRC_DIR).as_posix()
            for node in ast.walk(parsed_file(path))
            if isinstance(node, ast.Constant) and node.value == "E2E passed."
        )
    assert reports == ["core/management/commands/_e2e_run_result.py"]
