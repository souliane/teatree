"""Core finds exactly one overlay, the built-in default, and nothing installed can add a second."""

import ast
import subprocess
import sys
import tomllib
from pathlib import Path

from teatree.config import discovery
from teatree.config.discovery import default_overlay_override, overlay_entry_points
from tests._session_opt_in_env import CORE_TEST_OVERLAY

REPO_ROOT = Path(__file__).resolve().parents[2]
BUILT_IN = "teatree.seam_default.overlay:DefaultOverlay"


def test_the_built_in_default_is_the_one_answer_and_names_a_class_that_exists() -> None:
    module, _, class_name = discovery.BUILT_IN_OVERLAY.value.partition(":")
    source = REPO_ROOT / "src" / Path(*module.split(".")).with_suffix(".py")

    assert discovery.BUILT_IN_OVERLAY.value == BUILT_IN
    assert discovery.BUILT_IN_OVERLAY.name == "t3-teatree"
    assert class_name in {node.name for node in ast.parse(source.read_text()).body if isinstance(node, ast.ClassDef)}
    assert len(overlay_entry_points()) == 1


def test_an_override_answers_for_its_block_only() -> None:
    before = overlay_entry_points()

    with default_overlay_override("example.module:Example"):
        assert [(ep.name, ep.value) for ep in overlay_entry_points()] == [("t3-teatree", "example.module:Example")]

    assert overlay_entry_points() == before


def test_the_core_suite_answers_its_test_overlay_here_and_in_a_child_interpreter() -> None:
    probe = (
        "from teatree.config.discovery import overlay_entry_points; "
        "overlay = overlay_entry_points()[0].load(); print(overlay.__module__ + ':' + overlay.__qualname__)"
    )
    child = subprocess.run([sys.executable, "-c", probe], cwd=REPO_ROOT, capture_output=True, text=True, check=True)

    assert overlay_entry_points()[0].value == CORE_TEST_OVERLAY
    assert child.stdout.strip() == CORE_TEST_OVERLAY


def test_pyproject_declares_no_overlay_entry_point() -> None:
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]

    assert "teatree.overlays" not in project.get("entry-points", {})


def test_only_the_test_suite_setup_uses_the_override() -> None:
    users = {
        path.relative_to(REPO_ROOT).as_posix()
        for root in ("src", "tests", "scripts", "hooks")
        if (REPO_ROOT / root).is_dir()
        for path in (REPO_ROOT / root).rglob("*.py")
        if "default_overlay_override" in path.read_text(encoding="utf-8")
    }

    assert users == {
        "src/teatree/config/discovery.py",
        "tests/_moved_suite.py",
        "tests/_session_opt_in_env.py",
        "tests/teatree_config/test_one_built_in_overlay.py",
    }
