"""A Slack mention is read by one helper, so every caller agrees on the ``<@U1>`` and ``<@U1|label>`` forms."""

import re
from pathlib import Path

import pytest

from teatree.loop.owner_identity import mentioned_user_ids
from tests.conformance._src_tree import python_files

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_HOME = _SRC / "loop" / "owner_identity.py"


def test_no_module_but_the_home_reads_a_mention_itself() -> None:
    readers = [
        str(path.relative_to(_SRC))
        for path in python_files(_SRC)
        if path != _HOME and re.search(r'<@\(|<@\{[^}]*\}>"\s+in\b', path.read_text(encoding="utf-8"))
    ]
    assert readers == []


@pytest.mark.parametrize("text", ["<@U1> hi", "<@U1|factory> hi"])
def test_both_mention_forms_name_the_user(text: str) -> None:
    assert mentioned_user_ids(text) == {"U1"}
