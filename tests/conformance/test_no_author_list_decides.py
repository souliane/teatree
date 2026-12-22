"""No module compares an author to a list to decide a review, a merge or an intake; head provenance has one home."""

import ast
import re
from pathlib import Path

import teatree
from tests.conformance._src_tree import python_files

ROOT = Path(teatree.__file__).parent
AUTHOR_LIST_NAMES = frozenset(
    {
        "author_trust",
        "stranger_pr",
        "trusted_issue_authors",
        "effective_trusted_issue_authors",
        "trusted_handles",
        "is_trusted_author",
        "classify_author",
        "classify_pr_provenance",
        "decide_author_trust",
        "pr_is_admitted",
        "trusted_authors",
    }
)
HEAD_RULE_HOME = "core/review/head_provenance.py"
RETIRED_KEY_HOMES = ("config/declared_keys.txt", "config/known_settings.py")


def _names(source: str) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.keyword | ast.arg) and (name := getattr(node, "arg", None)):
            found.add(name)
        elif isinstance(node, ast.ImportFrom | ast.Import):
            module = getattr(node, "module", "") or ""
            found.update({*module.split("."), *(alias.name for alias in node.names)})
        elif isinstance(node, ast.FunctionDef | ast.ClassDef):
            found.add(node.name)
    return found


def _offenders() -> list[str]:
    offenders = []
    for path in python_files(ROOT):
        relative = path.relative_to(ROOT).as_posix()
        if "/migrations/" in relative:
            continue
        hits = _names(path.read_text(encoding="utf-8")) & AUTHOR_LIST_NAMES
        offenders.extend(f"{relative}: {name}" for name in sorted(hits))
    return offenders


def test_no_module_reads_an_author_list() -> None:
    assert _offenders() == []


def test_the_detector_finds_a_planted_author_list_read() -> None:
    planted = "from teatree.core.review.author_trust import classify_author\nclassify_author('a/b', 'x', pr_url='')\n"
    assert {"author_trust", "classify_author"} <= _names(planted) & AUTHOR_LIST_NAMES


def test_the_head_provenance_rule_has_one_home() -> None:
    definers = [
        path.relative_to(ROOT).as_posix()
        for path in python_files(ROOT)
        if re.search(r"^class MergeHead\b", path.read_text(encoding="utf-8"), re.MULTILINE)
    ]
    assert definers == [HEAD_RULE_HOME]


def test_the_identities_command_is_gone() -> None:
    assert not (ROOT / "core/management/commands/identities.py").exists()
    assert not (ROOT / "cli/identities.py").exists()


def test_the_author_list_setting_is_retired_not_live() -> None:
    declared = (ROOT / RETIRED_KEY_HOMES[0]).read_text(encoding="utf-8").splitlines()
    assert "RETIRED trusted_issue_authors" in declared
    assert "trusted_issue_authors" not in declared
