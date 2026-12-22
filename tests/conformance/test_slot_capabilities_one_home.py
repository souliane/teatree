"""What a slot needs from the worker has one home per concept: a second caller or copy fails here."""

import ast
from pathlib import Path

import pytest

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
SANDBOX = SRC / "agent_sandbox"


def _modules_calling(name: str) -> set[str]:
    return {
        str(path.relative_to(SRC))
        for path in python_files(SRC)
        if any(
            isinstance(node, ast.Call)
            and (
                (isinstance(node.func, ast.Name) and node.func.id == name)
                or (isinstance(node.func, ast.Attribute) and node.func.attr == name)
            )
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
    }


def _modules_spelling(text: str) -> set[str]:
    return {str(path.relative_to(SRC)) for path in python_files(SRC) if text in path.read_text(encoding="utf-8")}


@pytest.mark.parametrize(
    ("name", "home"),
    [
        ("mirror_hook_repos", {"agent_sandbox/capability_check.py"}),
        ("capability_park", {"agent_sandbox/dispatch.py", "agent_sandbox/worker_lane.py"}),
    ],
)
def test_the_pre_run_check_has_one_caller(name: str, home: set[str]) -> None:
    assert _modules_calling(name) == home


def test_one_download_follows_forge_redirects_and_decides_where_the_token_goes() -> None:
    assert _modules_spelling("has_redirect_location") == {"forge_client/forge_download.py"}


def test_only_the_mirror_writer_sends_a_slots_forge_urls_elsewhere() -> None:
    assert {str(path.relative_to(SRC)) for path in SANDBOX.glob("*.py") if "insteadOf" in path.read_text()} == {
        "agent_sandbox/hook_mirrors.py"
    }


def _park_budget_assignments(path: Path) -> list[str]:
    return [
        target.id
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name) and target.id.endswith(("DEFERRALS", "PARK_SECONDS"))
    ]


def test_how_often_and_how_long_a_dispatch_parks_is_set_next_to_the_park_count() -> None:
    assert {str(path.relative_to(SRC)) for path in SANDBOX.glob("*.py") if _park_budget_assignments(path)} == {
        "agent_sandbox/dispatch_settlement.py"
    }


def test_the_sandbox_reads_a_git_fetch_failure_through_the_clone_classifier() -> None:
    markers = ("does not appear to be a git repository", "could not read username")
    assert {
        str(path.relative_to(SRC))
        for path in SANDBOX.glob("*.py")
        if any(m in path.read_text().lower() for m in markers)
    } == set()
