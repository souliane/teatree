import ast
import re
from pathlib import Path

import pytest

from teatree.forge_identity import entries
from tests._factory_owned import instance_sources

SOURCE_ROOT = Path(entries.__file__).parents[1]
ENTRY_NAME = re.compile(rf"(?<![\w.]){re.escape(entries.ENTRY_ROOT)}")


def entry_name_lines(source: str) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and ENTRY_NAME.search(node.value)
    ]


def test_no_module_outside_the_resolver_names_a_credential_entry() -> None:
    named = {
        str(path.relative_to(SOURCE_ROOT)): lines
        for path in instance_sources()
        if path != Path(entries.__file__) and "migrations" not in path.parts
        if (lines := entry_name_lines(path.read_text(encoding="utf-8")))
    }

    assert named == {}


@pytest.mark.parametrize(
    "source",
    [
        f'ENTRY = "{entries.PAT_ENTRY}"\n',
        f'def f(account):\n    return f"{entries.ENTRY_ROOT}user/{{account}}/token"\n',
        f'NAMES = ("a", "{entries.FACTORY_BOT_ENTRY}")\n',
    ],
)
def test_the_scan_sees_a_plain_name_an_f_string_part_and_a_nested_name(source: str) -> None:
    assert entry_name_lines(source)


def test_the_scan_passes_a_module_that_only_imports_the_names() -> None:
    assert entry_name_lines("from teatree.forge_identity.entries import PAT_ENTRY\nread(PAT_ENTRY)\n") == []
