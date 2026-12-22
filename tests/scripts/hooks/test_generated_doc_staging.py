"""A generator writes and stages its page through one helper, and a drift check reads the page the index holds."""

import ast
from pathlib import Path

import pytest

from scripts.hooks import generated_doc_staging
from tests._git_repo import make_git_repo, run_git

HOOKS = Path(generated_doc_staging.__file__).parent
ONE_HOME = {"stage", "blob"}


def test_a_changed_page_is_written_and_staged_and_an_unchanged_one_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(generated_doc_staging.NO_STAGE_SETTING, raising=False)
    repo = make_git_repo(tmp_path / "repo")
    page = repo / "docs" / "generated" / "page.md"

    assert generated_doc_staging.write_generated(page, "one\n")
    assert not generated_doc_staging.write_generated(page, "one\n")
    assert run_git(repo, "diff", "--cached", "--name-only") == "docs/generated/page.md"


def test_the_switch_writes_without_staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(generated_doc_staging.NO_STAGE_SETTING, "1")
    repo = make_git_repo(tmp_path / "repo")

    assert generated_doc_staging.write_generated(repo / "page.md", "one\n")
    assert run_git(repo, "diff", "--cached", "--name-only") == ""


def test_a_drift_check_reads_the_index_then_the_working_tree(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path / "repo")
    (repo / "staged.md").write_text("in the index\n", encoding="utf-8")
    run_git(repo, "add", "staged.md")
    (repo / "staged.md").write_text("only in the working tree\n", encoding="utf-8")
    (repo / "untracked.md").write_text("untracked\n", encoding="utf-8")

    assert generated_doc_staging.staged_or_working_text(repo, "staged.md") == "in the index\n"
    assert generated_doc_staging.staged_or_working_text(repo, "untracked.md") == "untracked\n"
    assert generated_doc_staging.staged_or_working_text(repo, "absent.md") == ""


def _calls(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call):
            func = node.func
            names.add(func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", ""))
    return names


def test_no_other_hook_script_stages_a_page_or_reads_the_index_itself() -> None:
    offenders = [
        path.name
        for path in sorted(HOOKS.glob("*.py"))
        if path.name != "generated_doc_staging.py" and _calls(path) & ONE_HOME
    ]

    assert offenders == []
