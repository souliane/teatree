"""Which teatree MCP write tools cross one of the owner's four limits by their nature; names only, no I/O."""

from collections.abc import Mapping

from teatree.core.modelkit.owner_decision import AdminDecision

#: A teatree MCP tool that discards work, and what it does in words an admin reads on its card.
IRREVERSIBLE_TOOLS: Mapping[str, str] = {"worktree_teardown": "tear down a ticket's workspace"}
_MCP_MONEY = frozenset({"config_setting_set"})
_MCP_COLLEAGUE = frozenset(
    {
        "review_post_comment",
        "review_post_comments",
        "review_request_post",
        "gitlab_issue_note",
        "gitlab_issue_create",
        "gitlab_issue_close",
        "gitlab_issue_labels",
        "notify_post",
        "pr_post_test_plan",
        "review_reply_to_discussion",
        "review_resolve_discussion",
    }
)


def crossed_by_tool(tool_name: str) -> AdminDecision | None:
    """The limit a teatree MCP write tool crosses by its nature, else ``None``."""
    name = tool_name.rsplit("__", 1)[-1]
    if name in IRREVERSIBLE_TOOLS:
        return AdminDecision.IRREVERSIBLE
    if name in _MCP_MONEY:
        return AdminDecision.MONEY_OR_PLAN
    return AdminDecision.PUBLIC_POST if name in _MCP_COLLEAGUE else None
