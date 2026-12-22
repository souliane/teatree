"""A path's diff against the base is read with none of the checkout's own diff drivers, filters or colour."""

import ast
import shutil
import subprocess
from pathlib import Path

from teatree.utils import git

_GIT = shutil.which("git") or "/usr/bin/git"
_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"


def _git(repo: Path, *args: str) -> None:
    subprocess.run([_GIT, "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _checkout_with_its_own_diff_settings(tmp_path: Path) -> tuple[Path, Path]:
    repo, ran = tmp_path / "repo", tmp_path / "ran"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "page.ts").write_text("export const a = 1;\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "page.ts").write_text("export const a = 2;\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "change")
    driver = tmp_path / "driver.sh"
    driver.write_text(f"#!/bin/sh\ntouch {ran}\necho converted\n", encoding="utf-8")
    driver.chmod(0o755)
    (repo / ".gitattributes").write_text("*.ts diff=custom\n", encoding="utf-8")
    _git(repo, "config", "diff.external", str(driver))
    _git(repo, "config", "diff.custom.textconv", str(driver))
    _git(repo, "config", "color.diff", "always")
    _git(repo, "config", "diff.noprefix", "true")
    return repo, ran


def test_the_diff_of_a_path_runs_no_driver_of_the_checkout_and_reads_plain_text(tmp_path: Path) -> None:
    repo, ran = _checkout_with_its_own_diff_settings(tmp_path)

    diff = git.path_diff(str(repo), "main", "page.ts")

    assert not ran.exists()
    assert "-export const a = 1;\n+export const a = 2;\n" in diff
    assert "--- a/page.ts" in diff
    assert "\x1b[" not in diff


def test_the_e2e_need_record_builds_no_git_diff_of_its_own() -> None:
    tree = ast.parse((_SRC / "core" / "evidence" / "e2e_need_record.py").read_text(encoding="utf-8"))
    built = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.split()[:1] == ["diff"]
    ]
    runners = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr in {"run", "run_strict", "run_strict_verbatim"}
    ]
    assert (built, runners) == ([], [])
