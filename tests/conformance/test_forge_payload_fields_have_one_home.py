"""A field the forges spell differently is read in one home, so a GitHub item is never read with GitLab's key alone.

The home is :mod:`teatree.core.intake.forge_payload`; each backend reads its own forge's keys. Any other module that
reads both spellings of one field holds a second reader. ``CARRYING_THEIR_OWN_READER`` names the modules that still
do: it may only shrink, and a module that joins it is a defect.
"""

import ast

from teatree.core.intake import forge_payload
from tests.conformance._src_tree import SRC_DIR, src_modules

_HOME = "core/intake/forge_payload.py"
_BACKENDS = "backends/"
_FROZEN_HISTORY = "/migrations/"
SPELLED_TWICE = (("web_url", "html_url"), ("username", "login"), ("description", "body"))

CARRYING_THEIR_OWN_READER = frozenset(
    {
        "core/answering/work_item_filing.py",
        "core/gates/pr_budget_forge.py",
        "core/management/commands/_test_plan/mr_post.py",
        "core/management/commands/pr.py",
        "core/merge/head_overlap.py",
        "core/reply_transport.py",
        "core/review/forge_actors.py",
        "core/review/review_candidate.py",
        "core/review/verdict_findings_publish.py",
        "core/views/_gitlab_poll_payload.py",
        "loops/dream/gap_attach.py",
        "loops/dream/umbrella_ledger.py",
    }
)


def _keys_read(tree: ast.Module) -> set[str]:
    keys: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
            key = node.args[0] if node.args else None
        elif isinstance(node, ast.Subscript):
            key = node.slice
        else:
            continue
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            keys.add(key.value)
    return keys


def _reads_both_spellings(tree: ast.Module) -> bool:
    keys = _keys_read(tree)
    return any(first in keys and second in keys for first, second in SPELLED_TWICE)


def test_only_the_listed_modules_still_read_both_spellings_of_a_field() -> None:
    found = {
        relative
        for path, tree in src_modules()
        if not (relative := path.relative_to(SRC_DIR).as_posix()).startswith(_BACKENDS)
        and relative != _HOME
        and _FROZEN_HISTORY not in relative
        and _reads_both_spellings(tree)
    }

    assert found == CARRYING_THEIR_OWN_READER


def test_the_home_reads_every_spelling_the_pin_names() -> None:
    spelled = {*forge_payload.WEB_URL_KEYS, *forge_payload.LOGIN_KEYS, *forge_payload.BODY_KEYS}

    assert {key for pair in SPELLED_TWICE for key in pair} <= spelled


def test_a_planted_second_reader_is_seen() -> None:
    planted = ast.parse('url = item.get("web_url") or item["html_url"]')

    assert _reads_both_spellings(planted)
