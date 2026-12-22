"""The owner limit a teatree MCP write tool crosses by its nature."""

import pytest

from teatree.agents.coordinator_tool_limits import crossed_by_tool
from teatree.core.modelkit.owner_decision import AdminDecision

IRREVERSIBLE = AdminDecision.IRREVERSIBLE
PUBLIC_POST = AdminDecision.PUBLIC_POST
MONEY = AdminDecision.MONEY_OR_PLAN


class TestTeatreeTools:
    @pytest.mark.parametrize(
        ("tool", "limit"),
        [
            ("mcp__plugin_t3_teatree__worktree_teardown", IRREVERSIBLE),
            ("mcp__plugin_t3_teatree__config_setting_set", MONEY),
            ("mcp__plugin_t3_teatree__review_post_comment", PUBLIC_POST),
            ("mcp__plugin_t3_teatree__review_post_comments", PUBLIC_POST),
            ("mcp__plugin_t3_teatree__review_request_post", PUBLIC_POST),
            ("mcp__plugin_t3_teatree__gitlab_issue_note", PUBLIC_POST),
            ("mcp__plugin_t3_teatree__notify_post", PUBLIC_POST),
            ("mcp__plugin_t3_teatree__pr_post_test_plan", PUBLIC_POST),
            ("mcp__plugin_t3_teatree__review_reply_to_discussion", PUBLIC_POST),
            ("mcp__plugin_t3_teatree__review_resolve_discussion", PUBLIC_POST),
        ],
    )
    def test_a_write_tool_that_crosses_a_limit_by_its_nature_is_named_for_it(
        self, tool: str, limit: AdminDecision
    ) -> None:
        assert crossed_by_tool(tool) is limit

    @pytest.mark.parametrize(
        "tool",
        [
            "mcp__plugin_t3_teatree__ticket_get",
            "mcp__plugin_t3_teatree__task_list",
            "mcp__plugin_t3_teatree__notify_user",
            "mcp__plugin_t3_teatree__agent_mailbox_send",
        ],
    )
    def test_a_read_or_an_owner_facing_tool_is_left_alone(self, tool: str) -> None:
        assert crossed_by_tool(tool) is None
