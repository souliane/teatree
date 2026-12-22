"""Whether a personal instance with no forge writer writes with its own login is answered in one home only."""

import ast
from collections.abc import Iterator

import pytest

from teatree.deployment_mode import MODE_SETTING
from teatree.forge_writer import venue
from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files

HOME = "forge_writer/venue.py"
_WRITER_READS = frozenset({"writer_socket", "SOCKET_SETTING", venue.SOCKET_SETTING, "ForgeWriterRelay.for_venue"})
_MODE_CHECKS = frozenset(
    {
        "is_personal",
        "is_company",
        "stealth",
        "MODE_SETTING",
        MODE_SETTING,
        "DeploymentMode.PERSONAL",
        "DeploymentMode.COMPANY",
    }
)
_RENAMED_AND_ALIASED = """
from teatree.deployment_mode import is_personal as alone
from teatree.forge_writer.relay import ForgeWriterRelay as Relay

def renamed():
    return alone() and Relay.for_venue() is None
"""


def _aliases(tree: ast.Module) -> dict[str, str]:
    return {
        alias.asname: alias.name.rpartition(".")[2]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
        if alias.asname
    }


def _words(unit: ast.AST, aliases: dict[str, str]) -> set[str]:
    words: set[str] = set()
    for node in ast.walk(unit):
        if isinstance(node, ast.Name):
            words.add(aliases.get(node.id, node.id))
        elif isinstance(node, ast.Attribute):
            words.add(node.attr)
            if isinstance(node.value, ast.Name):
                words.add(f"{aliases.get(node.value.id, node.value.id)}.{node.attr}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            words.add(node.value)
    return words


def _units(tree: ast.Module) -> Iterator[ast.AST]:
    yield from (
        node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda)
    )
    yield from (
        node
        for node in tree.body
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Import | ast.ImportFrom)
    )


def _weighs_the_mode_against_the_writer(tree: ast.Module) -> bool:
    aliases = _aliases(tree)
    return any((words := _words(unit, aliases)) & _WRITER_READS and words & _MODE_CHECKS for unit in _units(tree))


def test_only_the_home_weighs_the_deployment_mode_against_the_forge_writer() -> None:
    weighing = {
        path.relative_to(SRC_DIR).as_posix()
        for path in python_files(SRC_DIR)
        if _weighs_the_mode_against_the_writer(parsed_file(path))
    }
    assert weighing == {HOME}


@pytest.mark.parametrize(
    ("source", "weighed"),
    [
        ("def mine():\n    return is_personal() and ForgeWriterRelay.for_venue() is None\n", True),
        ("def mine():\n    return deployment_mode.is_personal() and not writer_socket()\n", True),
        ("def mine():\n    return is_personal() and not os.environ.get(SOCKET_SETTING)\n", True),
        ('def mine():\n    return is_personal() and not os.environ.get("FACTORY_FORGE_WRITER_SOCKET")\n', True),
        ("def mine():\n    return not is_company() and not writer_socket()\n", True),
        ("def mine():\n    return stealth() and not writer_socket()\n", True),
        (_RENAMED_AND_ALIASED, True),
        ("def mine():\n    relay = ForgeWriterRelay.for_venue()\n    return is_personal() and relay is None\n", True),
        ("def stealth(project):\n    return is_personal() and not seen_alone(project)\n", False),
        ("relay = ForgeWriterRelay.for_venue()\n", False),
        ("def pool():\n    return is_personal() and OwnerPoolSource.for_venue()\n", False),
        ("def mode():\n    return is_personal()\ndef socket():\n    return writer_socket()\n", False),
    ],
    ids=[
        "relay",
        "socket-reader",
        "socket-setting",
        "socket-literal",
        "company-negated",
        "stealth",
        "renamed-and-aliased",
        "relay-in-a-local",
        "mode-alone",
        "writer-alone",
        "another-for-venue",
        "apart",
    ],
)
def test_the_walk_sees_a_second_copy_however_it_is_spelled(source: str, *, weighed: bool) -> None:
    assert _weighs_the_mode_against_the_writer(ast.parse(source)) is weighed
