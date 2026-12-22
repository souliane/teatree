"""Each dashboard page in the nav has a view test through the Django client and a browser test in the e2e lane."""

import ast
from pathlib import Path

from django.urls import reverse

from teatree.dash.views.base import NAV_ITEMS

_ROOT = Path(__file__).resolve().parents[2]
_VIEW_TESTS = _ROOT / "tests" / "teatree_dash"
_BROWSER_PAGES = _ROOT / "e2e" / "dash" / "test_layout.py"


def _dash_pages() -> list[str]:
    return [name for name, _label in NAV_ITEMS if name.startswith("dash:")]


def _browser_paths() -> set[str]:
    tree = ast.parse(_BROWSER_PAGES.read_text(encoding="utf-8"))
    pages = next(
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "PAGES" for t in node.targets)
    )
    return {ast.literal_eval(value) for value in pages.values}


def test_every_page_is_requested_by_a_view_test() -> None:
    sources = "\n".join(path.read_text(encoding="utf-8") for path in _VIEW_TESTS.rglob("test_*.py"))

    assert [name for name in _dash_pages() if f'"{name}"' not in sources] == []


def test_every_page_is_opened_by_the_browser_lane() -> None:
    assert [name for name in _dash_pages() if reverse(name) not in _browser_paths()] == []
