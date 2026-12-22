"""Push stage checks plan limits against the live diff before accepting it."""

import os
import subprocess
from pathlib import Path
from shutil import which

import pytest

from teatree.quality.push_gate import run_brief_constraints
from tests._git_repo import make_git_repo, run_git


def test_authorized_seed_changes_are_checked_against_real_git_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in tuple(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    repo = make_git_repo(tmp_path / "repo")
    relative = "src/teatree/core/migrations/0001_squashed.py"
    source = repo / relative
    source.parent.mkdir(parents=True)
    source.write_text("_LOOP_ROWS = ({'id': 1},)\noperations = []\n")
    run_git(repo, "add", "--", relative)
    run_git(repo, "commit", "-qm", "bootstrap seed")
    base = run_git(repo, "rev-parse", "HEAD")
    approved = "_LOOP_ROWS = ({'id': 1}, {'id': 2})\noperations = []\n"
    brief = "Update the frozen initial seed. No migration."
    source.write_text(approved)
    assert run_brief_constraints(repo, base_ref=base, brief=brief) == ()
    source.write_text(approved.replace("operations = []", "operations = [schema_change]"))
    assert run_brief_constraints(repo, base_ref=base, brief=brief)
    source.write_text(approved)
    assert run_brief_constraints(repo, base_ref=base, brief=brief) == ()
    later = source.with_name("0002_extra.py")
    later.write_text("operations = []\n")
    run_git(repo, "add", "--", later.relative_to(repo).as_posix())
    violations = run_brief_constraints(repo, base_ref=base, brief=brief)
    assert len(violations) == 1
    assert violations[0].target == later.relative_to(repo).as_posix()


def _git(repo: Path, *args: str) -> None:
    git_bin = which("git")
    if git_bin is None:
        message = "git executable unavailable"
        raise RuntimeError(message)
    subprocess.run([git_bin, *args], cwd=repo, check=True, capture_output=True)


def test_new_setting_named_by_plan_fails_push_check(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "fixture.invalid")
    source = tmp_path / "src" / "teatree" / "config" / "settings.py"
    source.parent.mkdir(parents=True)
    source.write_text("class AppSettings:\n    old: int = 1\n")
    _git(tmp_path, "add", "src/teatree/config/settings.py")
    _git(tmp_path, "commit", "-qm", "baseline")
    source.write_text("class AppSettings:\n    old: int = 1\n    new: int = 2\n")

    violations = run_brief_constraints(tmp_path, base_ref="HEAD", brief="Do not add a setting.")
    assert len(violations) == 1
    assert violations[0].kind == "no_setting"
    assert "AppSettings.new" in violations[0].detail


def test_renamed_module_compares_with_its_original_source(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "fixture.invalid")
    source = tmp_path / "src" / "teatree" / "config" / "old_settings.py"
    source.parent.mkdir(parents=True)
    source.write_text("class AppSettings:\n    old: int = 1\n")
    _git(tmp_path, "add", "src/teatree/config/old_settings.py")
    _git(tmp_path, "commit", "-qm", "baseline")
    renamed = source.with_name("settings.py")
    source.rename(renamed)
    _git(tmp_path, "add", "-A")

    assert run_brief_constraints(tmp_path, base_ref="HEAD", brief="Do not add a setting.") == ()

    renamed.write_text("class AppSettings:\n    old: int = 1\n    new: int = 2\n")
    violations = run_brief_constraints(tmp_path, base_ref="HEAD", brief="Do not add a setting.")
    assert len(violations) == 1
    assert "AppSettings.new" in violations[0].detail


def test_non_python_diff_entries_do_not_hide_a_forbidden_setting(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path / "repo")
    source = repo / "src" / "teatree" / "config" / "settings.py"
    source.parent.mkdir(parents=True)
    source.write_text("class AppSettings:\n    old: int = 1\n")
    readme = repo / "README.md"
    readme.write_text("Original operator notes.\n")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-qm", "fixture baseline")
    base = run_git(repo, "rev-parse", "HEAD")
    readme.write_text("Updated operator notes.\n")
    assert run_brief_constraints(repo, base_ref=base, brief="Do not add a setting.") == ()
    source.write_text("class AppSettings:\n    old: int = 1\n    extra: int = 2\n")
    violations = run_brief_constraints(repo, base_ref=base, brief="Do not add a setting.")
    assert len(violations) == 1
    assert violations[0].target == source.relative_to(repo).as_posix()
    assert "AppSettings.extra" in violations[0].detail
