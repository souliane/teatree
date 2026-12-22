"""Gating fitness tests for the per-service MCP tool groups.

Each forge/messaging/notion group registers iff a registered overlay declares
its ``Service`` — the same fail-closed contract the Sentry group pins.
"""

import asyncio
from unittest.mock import patch

from django.test import TestCase
from mcp.server.mcpserver import MCPServer

from teatree.backends.types import Service
from teatree.mcp.server import _SERVICE_GROUPS, build_server
from teatree.mcp.services_forge import register_github, register_gitlab
from teatree.mcp.services_notion import register as register_notion
from teatree.mcp.services_sentry import register as register_sentry
from teatree.mcp.services_sharepoint import register as register_sharepoint
from teatree.mcp.services_slack import register
from tests._overlay_hooks import ServiceOverlay

_GITLAB_TOOLS = {
    "gitlab_current_user",
    "gitlab_my_prs",
    "gitlab_review_requested",
    "gitlab_pr_author",
    "gitlab_pr_comments",
    "gitlab_issue",
    "gitlab_issue_comments",
    "gitlab_issue_search",
    "gitlab_issue_list_assigned",
    "gitlab_my_merged_prs",
    "gitlab_pr_get",
    "gitlab_pr_list",
    "gitlab_pr_diff",
    "gitlab_pr_checks",
    "gitlab_pr_commits",
    "gitlab_pr_update",
    "gitlab_repo_get",
    "gitlab_issue_create",
    "gitlab_issue_note",
    "gitlab_issue_close",
}
_GITHUB_TOOLS = {name.replace("gitlab_", "github_", 1) for name in _GITLAB_TOOLS}
_SLACK_TOOLS = {
    "slack_mentions",
    "slack_channel_history",
    "slack_thread_replies",
    "slack_permalink",
    "slack_react",
    "slack_unreact",
    "slack_edit",
    "slack_delete",
}
_NOTION_TOOLS = {
    "notion_page_status",
    "notion_replace",
    "notion_create",
    "notion_comment",
    "notion_archive",
    "notion_property_set",
    "notion_discussions",
    "notion_query",
}
_SENTRY_TOOLS = {
    "sentry_top_issues",
    "sentry_issue_get",
    "sentry_issue_events",
    "sentry_issue_resolve",
    "sentry_projects",
}
_SHAREPOINT_TOOLS = {
    "sharepoint_list",
    "sharepoint_cat",
    "sharepoint_verify_link",
    "sharepoint_verify_read_only",
}

_EVERY_TOOL_ID = frozenset(
    {
        "command_search",
        "config_setting_get",
        "config_setting_set",
        "coordinator_reply",
        "escalate",
        "factory_figures",
        "factory_score",
        "factory_signals",
        "forge_ingest_metrics",
        "gate_status",
        "gitlab_current_user",
        "gitlab_issue",
        "gitlab_issue_close",
        "gitlab_issue_comments",
        "gitlab_issue_create",
        "gitlab_issue_labels",
        "gitlab_issue_list_assigned",
        "gitlab_issue_note",
        "gitlab_issue_search",
        "gitlab_my_merged_prs",
        "gitlab_my_prs",
        "gitlab_pr_author",
        "gitlab_pr_comments",
        "gitlab_pr_checks",
        "gitlab_pr_commits",
        "gitlab_pr_diff",
        "gitlab_pr_get",
        "gitlab_pr_list",
        "gitlab_pr_update",
        "gitlab_repo_get",
        "gitlab_review_requested",
        "grant_list",
        "incoming_event_recent",
        "loop_stats",
        "notify_post",
        "notify_user",
        "notion_archive",
        "notion_comment",
        "notion_create",
        "notion_discussions",
        "notion_page_status",
        "notion_property_set",
        "notion_query",
        "notion_replace",
        "pr_create",
        "pr_for_ticket",
        "pr_merge",
        "pr_post_test_plan",
        "question_answer",
        "question_dismiss",
        "question_list",
        "question_record",
        "question_reopen",
        "record_e2e_run",
        "review_approve",
        "review_post_comment",
        "review_post_comments",
        "review_reply_to_discussion",
        "review_request_check",
        "review_request_post",
        "review_resolve_discussion",
        "sentry_issue_events",
        "sentry_issue_get",
        "sentry_issue_resolve",
        "sentry_projects",
        "sentry_top_issues",
        "sharepoint_cat",
        "sharepoint_list",
        "sharepoint_verify_link",
        "sharepoint_verify_read_only",
        "slack_channel_history",
        "slack_delete",
        "slack_edit",
        "slack_mentions",
        "slack_permalink",
        "slack_react",
        "slack_thread_replies",
        "slack_unreact",
        "task_complete",
        "task_create",
        "task_fail",
        "task_list",
        "telemetry_rows",
        "ticket_add_repos",
        "ticket_clear",
        "ticket_get",
        "ticket_list",
        "ticket_search",
        "ticket_start",
        "ticket_transition",
        "ticket_visit_phase",
        "worktree_status",
        "worktree_teardown",
    }
)
_EVERY_TOOL_ID |= {name.replace("gitlab_", "github_", 1) for name in _EVERY_TOOL_ID if name.startswith("gitlab_")}

_GROUP_BY_SERVICE = {
    Service.GITHUB: _GITHUB_TOOLS,
    Service.GITLAB: _GITLAB_TOOLS,
    Service.SLACK: _SLACK_TOOLS,
    Service.NOTION: _NOTION_TOOLS,
    Service.SENTRY: _SENTRY_TOOLS,
    Service.SHAREPOINT: _SHAREPOINT_TOOLS,
}
_ALL_SERVICE_TOOLS = set().union(*_GROUP_BY_SERVICE.values())

_REGISTRAR_BY_SERVICE = {
    Service.GITHUB: register_github,
    Service.GITLAB: register_gitlab,
    Service.SLACK: register,
    Service.NOTION: register_notion,
    Service.SENTRY: register_sentry,
    Service.SHAREPOINT: register_sharepoint,
}


def _tools_for(*services: Service) -> set[str]:
    with patch("teatree.mcp.server.get_all_overlays", return_value={"a": ServiceOverlay(*services)}):
        return {tool.name for tool in asyncio.run(build_server().list_tools())}


class TestServiceGroupGating(TestCase):
    def test_declaring_every_service_registers_exactly_the_pinned_tool_set(self) -> None:
        assert _tools_for(*Service) == _EVERY_TOOL_ID

    def test_declared_service_registers_only_its_group(self) -> None:
        for service, expected in _GROUP_BY_SERVICE.items():
            with self.subTest(service=service.value):
                names = _tools_for(service)
                assert expected <= names
                assert not (_ALL_SERVICE_TOOLS - expected) & names

    def test_no_declaration_registers_no_service_tools(self) -> None:
        assert not _ALL_SERVICE_TOOLS & _tools_for()


class TestRegistrarsBindToTheServerType(TestCase):
    """Each registrar puts its group on a bare server of the type `build_server` builds.

    Reached only through `_SERVICE_GROUPS`, a registrar whose server binding
    broke surfaces as a missing tool name — the same symptom as a gating bug.
    Calling each one directly names the binding instead.
    """

    def test_each_registrar_registers_its_group(self) -> None:
        for service, registrar in _REGISTRAR_BY_SERVICE.items():
            with self.subTest(service=service.value):
                server = MCPServer("test")
                registrar(server)
                assert _GROUP_BY_SERVICE[service] <= {tool.name for tool in asyncio.run(server.list_tools())}

    def test_the_server_wires_those_same_registrars(self) -> None:
        expected = {
            service: (registrar.__module__, registrar.__name__) for service, registrar in _REGISTRAR_BY_SERVICE.items()
        }
        assert expected == _SERVICE_GROUPS
