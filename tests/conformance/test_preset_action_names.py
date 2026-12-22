"""An administrator can name every explicit action of a shipped preset in the instance action list."""

import ast
from pathlib import Path

from teatree import personal_actions
from teatree.core.colleague_actions import ALL_ACTIONS, COLLEAGUE_ACTIONS
from teatree.loops.preset_seed import default_preset_specs
from teatree.personal_actions import RiskyAction


def test_every_explicit_shipped_preset_action_can_be_named_in_the_instance_action_list() -> None:
    shipped = {name for mode in default_preset_specs() for name in mode.allowed_actions}
    assert shipped - {ALL_ACTIONS} <= set(RiskyAction)


def test_the_instance_list_takes_its_shared_names_from_the_preset_registry() -> None:
    tree = ast.parse(Path(personal_actions.__file__).read_text(encoding="utf-8"))
    declaration = next(
        node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == RiskyAction.__name__
    )
    references = {
        node.value.attr
        for node in declaration.body
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Attribute)
        and isinstance(node.value.value, ast.Name)
        and node.value.value.id == "colleague_actions"
    }
    shared = {action.name.upper() for action in COLLEAGUE_ACTIONS if action.name in RiskyAction}
    assert {"REVIEW_NAG_POST", "MERGE_REACTION", "REVIEW_DONE_REACTION"} <= shared
    assert references == shared
