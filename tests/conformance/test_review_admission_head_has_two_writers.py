"""A reviewer ticket's admitted review head is recorded only where a reviewing task is minted for it."""

import ast
from collections import Counter

from tests.conformance._extra_walk import string_constants, writer_keys
from tests.conformance._src_tree import every_src_module

_HOME = "teatree/core/models/ticket_evidence.py"
_WRITER = "admit_review_at"
_KEY = "review_admitted_sha"
_KEY_NAME = "ADMITTED_HEAD_KEY"
_KEY_SITES = {"teatree/core/modelkit/review_state.py", _HOME, "teatree/core/review/started_review.py"}


def _admit_calls(tree: ast.Module) -> int:
    return sum(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == _WRITER
        for node in ast.walk(tree)
    )


def _names_the_key(node: ast.AST) -> bool:
    return (
        (isinstance(node, ast.Constant) and node.value == _KEY)
        or (isinstance(node, ast.Name) and node.id == _KEY_NAME)
        or (isinstance(node, ast.Attribute) and node.attr == _KEY_NAME)
        or (isinstance(node, ast.alias) and node.name == _KEY_NAME)
        or (isinstance(node, ast.keyword) and node.arg == _KEY)
    )


def test_only_the_scheduled_review_and_the_hand_ordered_enqueue_record_the_admitted_head_once_each() -> None:
    calls = +Counter({path: _admit_calls(tree) for path, tree in every_src_module()})

    assert calls == {"teatree/core/models/ticket_external_review.py": 1, "teatree/core/models/task_enqueue.py": 1}


def test_only_the_home_writes_the_admitted_head_key() -> None:
    writers = sorted(
        path
        for path, tree in every_src_module()
        if any(key == _KEY for _, key in writer_keys(tree, {**string_constants(tree), _KEY_NAME: _KEY}))
    )

    assert writers == [_HOME]


def test_the_admitted_head_key_is_named_only_where_it_is_defined_written_and_read() -> None:
    sites = {path for path, tree in every_src_module() if any(_names_the_key(node) for node in ast.walk(tree))}

    assert sites == _KEY_SITES


def test_the_census_sees_every_shape_a_second_writer_takes() -> None:
    shapes = (
        'ticket.merge_extra(set_keys={"review_admitted_sha": head})\n',
        "ticket.merge_extra(set_keys={review_state.ADMITTED_HEAD_KEY: head})\n",
        "from teatree.core.modelkit.review_state import ADMITTED_HEAD_KEY as KEY\n",
        "Ticket.objects.filter(pk=pk).update(review_admitted_sha=head)\n",
    )

    assert all(any(_names_the_key(node) for node in ast.walk(ast.parse(source))) for source in shapes)
