"""The PR URL the ship path records and the URL the own-MR scanner keys the fix claim by are read by one function.

A second reader of ``web_url`` on either side could spell one merge request two ways and start two red fixes.
"""

import ast

from tests.conformance._src_tree import REPO_ROOT

_SRC = REPO_ROOT / "src" / "teatree"
_CLAIM_PATH = (
    "core/runners/ship.py",
    "core/management/commands/_ensure_pr.py",
    "loop/scanners/my_prs.py",
)
_URL_FIELDS = frozenset({"web_url", "html_url"})


def url_fields_read(source: str) -> list[str]:
    return [
        node.value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in _URL_FIELDS
    ]


def test_the_ship_record_and_the_scanner_read_the_url_through_forge_pr_url() -> None:
    assert {path: found for path in _CLAIM_PATH if (found := url_fields_read((_SRC / path).read_text()))} == {}


def test_the_pin_sees_a_second_reader() -> None:
    assert url_fields_read('url = pr.get("web_url") or ""') == ["web_url"]
