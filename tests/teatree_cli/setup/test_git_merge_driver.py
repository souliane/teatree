"""A generated page merges as text with an advisory, and the driver is registered only where it is declared."""

from pathlib import Path

import pytest

from scripts.hooks import git_merge_generated
from teatree.cli.setup.git_merge_driver import DRIVER_SCRIPT, declares_driver, install_merge_driver
from tests._git_repo import make_git_repo, run_git

BASE = "a\nb\nc\n"


def _sides(tmp_path: Path, ours: str, theirs: str) -> tuple[str, str, str]:
    paths = []
    for name, text in (("base", BASE), ("ours", ours), ("theirs", theirs)):
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        paths.append(str(path))
    return paths[0], paths[1], paths[2]


def test_two_edits_to_different_lines_merge_cleanly_and_ask_for_a_regeneration(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, ours, theirs = _sides(tmp_path, "A\nb\nc\n", "a\nb\nC\n")

    assert git_merge_generated.main([base, ours, theirs, "docs/generated/cli-reference.md"]) == 0
    assert Path(ours).read_text(encoding="utf-8") == "A\nb\nC\n"
    assert "docs/generated/cli-reference.md was merged as text" in capsys.readouterr().err


def test_two_edits_to_one_line_stay_a_conflict(tmp_path: Path) -> None:
    base, ours, theirs = _sides(tmp_path, "x\nb\nc\n", "y\nb\nc\n")

    assert git_merge_generated.main([base, ours, theirs, "docs/generated/cli-reference.md"]) == 1
    assert "<<<<<<< ours" in Path(ours).read_text(encoding="utf-8")


def test_too_few_arguments_is_a_usage_error() -> None:
    assert git_merge_generated.main(["only-one"]) == 2


def test_a_checkout_that_declares_the_driver_gets_it_registered_with_its_own_script(tmp_path: Path) -> None:
    checkout = make_git_repo(tmp_path / "repo")
    (checkout / ".gitattributes").write_text("docs/generated/** merge=generated\n", encoding="utf-8")
    (checkout / DRIVER_SCRIPT).parent.mkdir(parents=True)
    (checkout / DRIVER_SCRIPT).write_text("", encoding="utf-8")

    line = install_merge_driver(checkout)

    assert declares_driver(checkout)
    assert line.startswith("OK")
    assert run_git(checkout, "config", "merge.generated.driver") == f"uv run python {DRIVER_SCRIPT} %O %A %B %P"


def test_a_checkout_without_the_attribute_does_not_declare_the_driver(tmp_path: Path) -> None:
    assert not declares_driver(make_git_repo(tmp_path / "repo"))
