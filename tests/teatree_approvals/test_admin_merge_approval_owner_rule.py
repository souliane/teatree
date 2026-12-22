"""The owner's merge rule applies on a personal instance only, whatever action list a company instance sets."""

import os
from unittest.mock import patch

import pytest

from teatree.approvals import admin_merge_approval
from teatree.deployment_mode import MODE_SETTING
from teatree.personal_actions import PERSONAL_ACTIONS_SETTING
from teatree.utils.pr_ref import PrRef
from tests._declared_repos import BOT_ACTIONS, declaring, entry

REF = PrRef("example-group/example-factory", 7, "gitlab")


def _merge_rule_applied(mode: str) -> bool:
    environment = {MODE_SETTING: mode, PERSONAL_ACTIONS_SETTING: "own_mr_merge"}
    with (
        patch.dict(os.environ, environment),
        patch.object(admin_merge_approval, "refuses_write", return_value=False),
        declaring([entry("factory", REF.slug, actions=list(BOT_ACTIONS))]),
        patch.object(admin_merge_approval, "_assert_personal_merge_rule") as owner_rule,
    ):
        admin_merge_approval.assert_approved(REF, "a" * 40)
    return owner_rule.called


@pytest.mark.parametrize(("mode", "applied"), [("personal", True), ("company", False)])
def test_a_list_without_solo_merge_applies_the_owner_s_rule_only_on_a_personal_instance(
    mode: str, *, applied: bool
) -> None:
    assert _merge_rule_applied(mode) is applied
