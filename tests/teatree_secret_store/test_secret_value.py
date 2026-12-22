import ast
from pathlib import Path

import pytest

from teatree.secret_store import secret_value
from teatree.secret_store.secret_value import SecretValueError, one_line_value
from tests._factory_owned import SRC_ROOT, instance_sources

INSTANCE_ROOT = SRC_ROOT


def _tests_for_a_carriage_return(path: Path) -> bool:
    return any(
        isinstance(node, ast.Compare)
        and isinstance(node.left, ast.Constant)
        and node.left.value == "\r"
        and any(isinstance(op, ast.In) for op in node.ops)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
    )


def test_the_one_line_rule_for_a_secret_value_has_one_home() -> None:
    homes = [path.relative_to(INSTANCE_ROOT) for path in instance_sources() if _tests_for_a_carriage_return(path)]

    assert homes == [Path(secret_value.__file__).relative_to(INSTANCE_ROOT)]


@pytest.mark.parametrize("raw", ["", "   ", "\n", "a\nb", "a\rb", "tok\0en", "\0"])
def test_a_blank_multi_line_or_nul_bearing_value_is_refused(raw: str) -> None:
    with pytest.raises(SecretValueError):
        one_line_value(raw)


@pytest.mark.parametrize("raw", ["tok", "tok\n", "tok\r\n"])
def test_one_trailing_line_end_is_dropped_and_the_value_kept(raw: str) -> None:
    assert one_line_value(raw) == "tok"
