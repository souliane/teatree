"""Whether this role mounts a model login is decided in one home: no other module weighs a role against the logins."""

import ast
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.conformance._src_tree import parsed_file, python_files, walk_nodes

_SRC = Path(__file__).resolve().parents[2] / "src"
_REGISTRY = "teatree/secret_store/secret_registry.py"
_HOME = "teatree/boot/boot_model_lane.py"
_MODEL_LOGIN_WORDS = frozenset(
    {
        "MODEL_READERS",
        "CLAUDE_LOGIN",
        "ANTHROPIC_API_KEY",
        "ModelLane",
        "TokenKind",
        "mounted_accounts",
        "resolve_subscription_credential",
        "resolve_api_key_credential",
    }
)
_ROLE_WORDS = frozenset({"ROLE_SETTING", "FACTORY_ROLE", "AGENT_ROLE"})


def _words(tree: ast.Module) -> set[str]:
    words: set[str] = set()
    for node in walk_nodes(tree):
        if isinstance(node, ast.Name):
            words.add(node.id)
        elif isinstance(node, ast.Attribute):
            words.add(node.attr)
        elif isinstance(node, ast.alias):
            words.add(node.name.rpartition(".")[2])
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            words.add(node.value)
    return words


def _compares_with_the_worker(tree: ast.Module) -> bool:
    return any(
        (isinstance(side, ast.Attribute) and side.attr == "WORKER")
        or (isinstance(side, ast.Constant) and side.value == "worker")
        for node in walk_nodes(tree)
        if isinstance(node, ast.Compare)
        for side in (node.left, *node.comparators)
    )


def _names_the_model_readers(tree: ast.Module) -> bool:
    return "MODEL_READERS" in _words(tree)


def _weighs_a_role_against_model_logins(tree: ast.Module) -> bool:
    words = _words(tree)
    reads_a_role = bool(words & _ROLE_WORDS) or _compares_with_the_worker(tree)
    return reads_a_role and bool(words & _MODEL_LOGIN_WORDS)


def _modules(judge: Callable[[ast.Module], bool]) -> set[str]:
    return {path.relative_to(_SRC).as_posix() for path in python_files(_SRC) if judge(parsed_file(path))}


def test_outside_the_registry_only_the_home_names_the_model_readers() -> None:
    assert _modules(_names_the_model_readers) - {_REGISTRY} == {_HOME}


def test_only_the_home_weighs_the_deployed_role_against_the_model_logins() -> None:
    assert _modules(_weighs_a_role_against_model_logins) == {_HOME}


@pytest.mark.parametrize(
    ("source", "named"),
    [
        ("mounts = role in MODEL_READERS\n", True),
        ("mounts = role in secret_registry.MODEL_READERS\n", True),
        ("mounts = role in INTEGRATION_READERS\n", False),
    ],
    ids=["bare-name", "attribute", "another-row"],
)
def test_the_walk_sees_the_readers_however_they_are_named(source: str, *, named: bool) -> None:
    assert _names_the_model_readers(ast.parse(source)) is named


@pytest.mark.parametrize(
    ("source", "weighed"),
    [
        ('held = os.environ.get("FACTORY_ROLE") == "worker" and mounted_accounts("oauth")\n', True),
        ("held = role == Role.WORKER and bool(TokenKind.OAUTH)\n", True),
        ("held = os.environ.get(ROLE_SETTING) and resolve_api_key_credential()\n", True),
        ('apply = os.environ.get(ROLE_SETTING) != "worker"\n', False),
        ('held = mounted_accounts("oauth")\n', False),
    ],
    ids=["role-text-and-mounts", "worker-member", "role-setting-and-resolver", "role-alone", "logins-alone"],
)
def test_the_walk_sees_a_role_weighed_against_the_logins(source: str, *, weighed: bool) -> None:
    assert _weighs_a_role_against_model_logins(ast.parse(source)) is weighed
