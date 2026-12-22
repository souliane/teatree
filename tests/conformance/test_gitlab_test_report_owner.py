"""One reader interprets GitLab JUnit outcomes for the CI command and own-MR repair."""

from pathlib import Path

from tests.conformance._src_tree import python_files


def test_gitlab_test_case_statuses_are_interpreted_in_one_place() -> None:
    source = Path(__file__).resolve().parents[2] / "src/teatree"
    readers = {
        path.relative_to(source).as_posix() for path in python_files(source) if '/test_report"' in path.read_text()
    }
    assert readers == {"backends/gitlab/ci.py"}
