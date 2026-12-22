"""The triage-hold label is spelled once, and the two removed admission labels are named nowhere in the tree."""

import ast
from pathlib import Path

import teatree
from teatree.core.models.implemented_issue_marker import NEEDS_TRIAGE_LABEL
from teatree.smoke import smoke_rubric
from teatree.utils.run import run_checked
from tests.conformance._src_tree import python_files

ROOT = Path(teatree.__file__).parent
REPO = Path(__file__).resolve().parents[2]
HOME = "core/models/implemented_issue_marker.py"
#: The forge-write allowlist is configuration data of its own: fnmatch globs for every label the overlay may write.
FORGE_WRITE_ALLOWLIST = "seam_default/overlay_settings.py"
REMOVED_LABELS = ("t3-auto", "factory-auto")
#: A recorded smoke run quotes the labels its issue carried on the day it ran.
RECORDED_RUNS = {smoke_rubric.PATH}
#: A report cache stores the titles of merged merge requests as the forge returned them.
GENERATED_CACHES = {"docs/ci-cost/cache.json", "docs/mr-categories/cache.json"}


def _spelled(tree: ast.Module) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.casefold() == NEEDS_TRIAGE_LABEL
    ]


def test_the_triage_hold_label_is_spelled_only_in_its_home() -> None:
    spelled = [
        f"{rel}:{line}"
        for path in python_files(ROOT)
        if (rel := path.relative_to(ROOT).as_posix()) not in {HOME, FORGE_WRITE_ALLOWLIST}
        for line in _spelled(ast.parse(path.read_text(encoding="utf-8")))
    ]

    assert spelled == []


def test_the_pin_sees_a_second_spelling() -> None:
    planted = ast.parse('LABELS = {"nit", "bug"}\ndef f():\n    return ("Needs-Triage",)\n')

    assert _spelled(planted) == [3]


def _naming(text: str, names: tuple[str, ...]) -> list[int]:
    return [
        number
        for number, line in enumerate(text.splitlines(), start=1)
        if any(name in line.casefold() for name in names)
    ]


def _tracked_files() -> list[str]:
    listed = run_checked(["git", "-C", str(REPO), "ls-files", "-z"]).stdout
    return [name for name in listed.split("\0") if name]


def _tracked_lines_naming(names: tuple[str, ...], *, allowed: set[str]) -> list[str]:
    this_file = Path(__file__).resolve().relative_to(REPO).as_posix()
    found: list[str] = []
    for name in _tracked_files():
        if name in {this_file, *allowed}:
            continue
        try:
            text = (REPO / name).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        found += [f"{name}:{line}" for line in _naming(text, names)]
    return found


def test_no_tracked_file_names_a_removed_admission_label() -> None:
    assert _tracked_files()
    assert _tracked_lines_naming(REMOVED_LABELS, allowed=RECORDED_RUNS | GENERATED_CACHES) == []


def test_the_scan_sees_a_planted_label() -> None:
    assert _naming('labels = ["nit", "T3-Auto"]\nok = 1\nflag = "Factory-Auto"\n', REMOVED_LABELS) == [1, 3]
