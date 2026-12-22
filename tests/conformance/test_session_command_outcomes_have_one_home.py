"""What outcomes mean a delivered message reached its task is named once, on ``SessionCommand``."""

import ast

from teatree.agents.live_control import ControlOutcome
from teatree.core.models import SessionCommand
from tests.conformance._src_tree import SRC_DIR, src_modules

HOME = "core/models/thread_binding.py"
SPECIFIC = frozenset(
    {
        "accepted_current_turn",
        "accepted_new_turn",
        "accepted_inbox_read",
        "queued_followup",
        "queued_resume",
        "answered_resume",
    }
)
VOCABULARY = SPECIFIC | {"queued", "rejected", "unknown_delivery", "unknown_session", "unknown_task"}


def test_no_module_lists_these_outcomes_inline_beside_the_named_sets() -> None:
    inline = sorted(
        f"{path.relative_to(SRC_DIR)}:{node.lineno}"
        for path, tree in src_modules()
        if "migrations" not in path.parts and str(path.relative_to(SRC_DIR)) != HOME
        for node in ast.walk(tree)
        if isinstance(node, ast.Set | ast.List | ast.Tuple)
        for words in [{item.value for item in node.elts if isinstance(item, ast.Constant)}]
        if len(words & VOCABULARY) >= 2 and words & SPECIFIC
    )

    assert not inline, f"a hand-copied list of delivery outcomes; use a named set of SessionCommand: {inline}"


def test_the_named_sets_agree_with_the_live_control_vocabulary() -> None:
    live = {ControlOutcome.ACCEPTED_CURRENT_TURN.value, ControlOutcome.ACCEPTED_NEW_TURN.value}

    assert live == SessionCommand.TAKEN_BY_LIVE_SESSION
    assert SessionCommand.TAKEN_BY_LIVE_SESSION <= SessionCommand.TAKEN_IN_PLACE <= SessionCommand.REACHED_THE_RUN
    assert SessionCommand.REACHED_THE_RUN <= VOCABULARY
