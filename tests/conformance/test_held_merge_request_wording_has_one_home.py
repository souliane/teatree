"""The words a held merge request waits with are written in their one home."""

import ast

from tests.conformance._src_tree import REPO_ROOT, src_modules

_WORDS = "the merge request waits for "
#: The model layer may not import the push package, so the shipping mint's refusal writes the words itself.
_HOMES = {"src/teatree/core/push/pr_withheld.py", "src/teatree/core/models/ticket_status.py"}


def _writes_the_words(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Constant) and isinstance(node.value, str) and _WORDS in node.value
        for node in ast.walk(tree)
    )


def test_only_the_home_writes_the_held_merge_request_words() -> None:
    writers = {str(path.relative_to(REPO_ROOT)) for path, tree in src_modules() if _writes_the_words(tree)}

    assert writers == _HOMES
