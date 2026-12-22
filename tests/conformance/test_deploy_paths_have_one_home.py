"""Every deploy path is read from ``teatree.deploy_layout``: no other module of src or tests spells one."""

import ast
from pathlib import Path

import pytest

from teatree import deploy_layout
from teatree.deploy_layout import DEPLOY_DIR, IMAGE_SRC_DIR
from tests.conformance._src_tree import python_files

REPO_ROOT = Path(__file__).resolve().parents[2]
SCANNED = ("src", "tests")
HOME = Path(deploy_layout.__file__).resolve().relative_to(REPO_ROOT).as_posix()
THIS = Path(__file__).resolve().relative_to(REPO_ROOT).as_posix()
PREFIXES = (f"{DEPLOY_DIR}/", f"./{DEPLOY_DIR}/", f"{IMAGE_SRC_DIR}/{DEPLOY_DIR}/")
#: Path segments that spell the layout by hand: the deploy directory itself, and the retired provider directory.
SEGMENTS = frozenset({DEPLOY_DIR, "gcp"})
PATH_TYPES = frozenset({"Path", "PurePath", "PurePosixPath"})
_SUBSTRATE = "a merge-gate path class (every path under deploy/), not a file the kit ships"
_MANAGED_REPO = "a path in a managed repository, not in this tree"
_COMMAND = "a shell command a hook or guard reads, not a path this tree holds"
ALLOWED: dict[tuple[str, str], str] = {
    ("src/teatree/core/models/merge_clear.py", "deploy/"): _SUBSTRATE,
    ("tests/teatree_core/models/test_merge_clear_substrate_paths.py", "deploy/"): _SUBSTRATE,
    ("tests/teatree_merge_gates/test_mandatory_e2e_ticket_repos.py", "deploy/token_pool.sh"): _MANAGED_REPO,
    ("tests/teatree_seam_default/test_hook_e2e_scope_worktree_repos.py", "deploy/token_pool.sh"): _MANAGED_REPO,
    ("tests/teatree_seam_default/test_mandatory_e2e_scope.py", "deploy/token_pool.sh"): _MANAGED_REPO,
    (
        "tests/teatree_hooks/test_secret_file_print_detect.py",
        "deploy/gcp/t3 teatree secrets get ci/deploy-token",
    ): _COMMAND,
    ("tests/test_bash_command_blocker.py", "./deploy/gcp/t3 teatree run tests"): _COMMAND,
}


def _is_path_call(func: ast.expr) -> bool:
    return (isinstance(func, ast.Name) and func.id in PATH_TYPES) or (
        isinstance(func, ast.Attribute) and func.attr == "joinpath"
    )


def _segments(nodes: list[ast.expr]) -> set[str]:
    return {node.value for node in nodes if isinstance(node, ast.Constant) and node.value in SEGMENTS}


def deploy_spellings(source: str) -> set[str]:
    spelled: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith(PREFIXES):
            spelled.add(node.value)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            spelled |= _segments([node.left, node.right])
        elif isinstance(node, ast.Call) and _is_path_call(node.func):
            spelled |= _segments(node.args)
    return spelled


def _found() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for directory in SCANNED:
        for path in python_files(REPO_ROOT / directory):
            relative = path.relative_to(REPO_ROOT).as_posix()
            if relative not in {HOME, THIS} and "__pycache__" not in path.parts:
                found |= {(relative, spelled) for spelled in deploy_spellings(path.read_text(encoding="utf-8"))}
    return found


def test_no_module_but_the_layout_spells_a_deploy_path() -> None:
    assert _found() - ALLOWED.keys() == set()


def test_every_allowed_spelling_is_still_there() -> None:
    assert ALLOWED.keys() - _found() == set()


@pytest.mark.parametrize(
    "source",
    [
        'BASE = "deploy/image/Dockerfile.base"',
        'GUARDED = "/src/deploy/image/priv-bin"',
        'ROOT = REPO / "deploy" / "image"',
        'ROOT = Path("deploy")',
        'ROOT = REPO.joinpath("gcp")',
    ],
)
def test_a_hand_spelled_deploy_path_is_found(source: str) -> None:
    assert deploy_spellings(source)


@pytest.mark.parametrize(
    "source",
    [
        'STEPS = ("merge", "deploy")',
        'ROOTS = ("src", "deploy")',
        "BASE = REPO / BASE_DOCKERFILE",
        'NOTE = "redeploy/"',
    ],
)
def test_a_word_or_a_constant_read_is_not_a_spelling(source: str) -> None:
    assert not deploy_spellings(source)
