"""Every shipped mode that merges our own merge requests lists their whole follow-up, and one rule reads a list.

``listed_allows`` is the one answer to "does this list let the action out": a stored mode, the names a mode reports
as allowed, the dashboard's shipped column and the instance's ``FACTORY_PERSONAL_ACTIONS`` ceiling all ask it, so
holding one action holds exactly that action wherever it is listed.
"""

from teatree.core.colleague_actions import ALL_ACTIONS, OWN_MR_ACTIONS, OWN_MR_MERGE
from teatree.loops.preset_seed import default_preset_specs
from tests.conformance._src_tree import calls, every_src_module

RULE = "listed_allows"
ASKERS = frozenset(
    {
        "teatree/core/colleague_actions.py",
        "teatree/core/models/loop_preset.py",
        "teatree/dash/loop_matrix.py",
        "teatree/personal_actions.py",
    }
)


def test_every_shipped_mode_that_merges_our_merge_requests_lists_all_their_follow_up() -> None:
    shipping = {
        spec.name: set(spec.allowed_actions)
        for spec in default_preset_specs()
        if OWN_MR_MERGE in spec.allowed_actions and ALL_ACTIONS not in spec.allowed_actions
    }

    assert "maintenance" in shipping
    assert {name for name, allowed in shipping.items() if not allowed >= OWN_MR_ACTIONS} == set()


def test_whether_a_list_lets_an_action_out_is_asked_of_the_one_rule() -> None:
    assert {path for path, tree in every_src_module() if calls(tree, RULE)} == ASKERS
