"""A review request's channel is decided by the repository table's row and nowhere else.

``ReviewChannel`` values are built only where the table declares them, no reader asks an overlay-wide
channel, and the guard takes the channel of the merge request in hand instead of a default.
"""

import ast
import inspect

from teatree.core.gates.review_request_guard import resolve_guard_target
from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files

TABLE = "seam_default/repos.py"
_OVERLAY_WIDE_CHANNEL_NAMES = {"get_review_channel", "review_channel_id", "REVIEW_CHANNEL_ID", "REVIEW_CHANNEL"}


def _name_of(node: ast.AST) -> str:
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")


def decides_a_channel_outside_the_table(tree: ast.AST) -> list[str]:
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _name_of(node.func) == "ReviewChannel":
            found.append(f"builds a ReviewChannel (line {node.lineno})")
        if isinstance(node, ast.Attribute | ast.Name) and _name_of(node) in _OVERLAY_WIDE_CHANNEL_NAMES:
            found.append(f"reads an overlay-wide review channel `{_name_of(node)}` (line {node.lineno})")
    return found


def _violations_in_src() -> dict[str, list[str]]:
    return {
        str(path.relative_to(SRC_DIR)): found
        for path in python_files(SRC_DIR)
        if str(path.relative_to(SRC_DIR)) != TABLE and (found := decides_a_channel_outside_the_table(parsed_file(path)))
    }


def test_the_source_tree_decides_no_review_channel_outside_the_repository_table() -> None:
    assert _violations_in_src() == {}


def test_a_module_that_builds_a_channel_or_reads_an_overlay_wide_one_is_flagged() -> None:
    planted = ast.parse(
        "def where(overlay):\n"
        "    name, channel_id = overlay.config.get_review_channel()\n"
        "    return ReviewChannel(name, channel_id)\n"
    )

    assert set(decides_a_channel_outside_the_table(planted)) == {
        "reads an overlay-wide review channel `get_review_channel` (line 2)",
        "builds a ReviewChannel (line 3)",
    }


def test_the_table_itself_is_where_the_channels_are_built() -> None:
    assert decides_a_channel_outside_the_table(parsed_file(SRC_DIR / TABLE))


def test_the_guard_takes_the_channel_of_the_merge_request_in_hand() -> None:
    parameter = inspect.signature(resolve_guard_target).parameters["channel_id"]

    assert parameter.default is inspect.Parameter.empty
