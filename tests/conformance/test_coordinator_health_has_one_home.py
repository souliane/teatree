"""Coordinator latency and cost are computed in one module: ``core/factory/coordinator_health.py``.

A second module that builds a coordinator health fingerprint, or reads the coordinator reply claims,
would decide the same question with its own thresholds.
"""

import ast
from collections.abc import Callable, Iterator
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_modules

_HOME = SRC_DIR / "core" / "factory" / "coordinator_health.py"
_CLAIM_KEY_HOME = SRC_DIR / "core" / "notify_ledger.py"
_CLAIM_WRITER = SRC_DIR / "agents" / "owner_answer.py"
#: The retract action finds the claim of one of its own replies through the one key; it builds none.
_CLAIM_RETRACTOR = SRC_DIR / "core" / "answering" / "coordinator_actions.py"

_SIGNAL_SPELLINGS = ("coordinator:", "coordinator_latency", "coordinator_cost")
_CLAIM_KEY_LITERAL = "coordinator-reply:"
_CLAIM_KEY_NAMES = frozenset({"coordinator_reply_key", "COORDINATOR_REPLY_KEY_PREFIX"})


def _string_constants(tree: ast.Module) -> Iterator[tuple[int, str]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value


def _signal_lines(tree: ast.Module) -> list[int]:
    return [line for line, value in _string_constants(tree) if value.startswith(_SIGNAL_SPELLINGS)]


def _claim_key_literal_lines(tree: ast.Module) -> list[int]:
    return [line for line, value in _string_constants(tree) if value.startswith(_CLAIM_KEY_LITERAL)]


def _names_the_claim_key(node: ast.AST) -> bool:
    if isinstance(node, ast.ImportFrom):
        return any(alias.name in _CLAIM_KEY_NAMES for alias in node.names)
    spelled = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""
    return spelled in _CLAIM_KEY_NAMES


def _claim_key_name_lines(tree: ast.Module) -> list[int]:
    return [node.lineno for node in ast.walk(tree) if _names_the_claim_key(node)]


def _offences(detector: Callable[[ast.Module], list[int]], allowed: frozenset[Path]) -> list[str]:
    return [
        f"{path.relative_to(SRC_DIR)}:{line}"
        for path, tree in parsed_modules(SRC_DIR)
        if path not in allowed
        for line in detector(tree)
    ]


def test_only_the_home_builds_a_coordinator_health_signal() -> None:
    assert _offences(_signal_lines, frozenset({_HOME})) == []


def test_the_reply_claim_key_is_spelled_in_one_place() -> None:
    assert _offences(_claim_key_literal_lines, frozenset({_CLAIM_KEY_HOME})) == []


def test_only_the_writer_the_retractor_and_the_home_use_the_reply_claim_key() -> None:
    assert _offences(_claim_key_name_lines, frozenset({_CLAIM_KEY_HOME, _CLAIM_WRITER, _CLAIM_RETRACTOR, _HOME})) == []


def test_the_home_reads_the_reply_claims_through_the_one_key() -> None:
    home = ast.parse(_HOME.read_text(encoding="utf-8"))

    assert _claim_key_name_lines(home)
    assert _claim_key_name_lines(ast.parse(_CLAIM_WRITER.read_text(encoding="utf-8")))


def test_the_detectors_see_each_spelling() -> None:
    signal = ast.parse("HealthSignal(fingerprint=f'coordinator:{name}', kind='coordinator_cost')")
    claim = ast.parse("from teatree.core.notify_ledger import coordinator_reply_key\nkey = f'coordinator-reply:{c}'")

    assert _signal_lines(signal) == [1, 1]
    assert _claim_key_literal_lines(claim) == [2]
    assert _claim_key_name_lines(claim) == [1]
