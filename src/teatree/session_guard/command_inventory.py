"""Every `t3` command and teatree MCP tool, classified in data for the admin's deny list.

A test walks the live command and tool trees, so a leaf in no row fails CI instead of passing as neutral.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum

MCP_PREFIX = "mcp__teatree__"
REPO_POST_VALUE_OPTIONS = (
    "--body",
    "--body-file",
    "--evidence-json",
    "--envelope-file",
    "--order-text",
    "--file",
    "--line",
    "-m",
    "--blast-class",
    "--cause",
    "--detail",
    "--findings-json",
    "--gh-verify-result",
    "--head-sha",
    "--label",
    "--lock-holder",
    "--purpose",
    "--reason",
    "--repo",
    "--reviewed-sha",
    "--reviewer-identity",
    "--rubric-grades-json",
    "--sha",
    "--spec",
    "--sweep-run-id",
    "--ticket-id",
    "--title",
    "--verdict",
)


class ActionKind(StrEnum):
    MERGE = "merge"
    APPROVE = "approve"
    PUBLIC_POST = "public_post"
    FOREIGN_PUSH = "foreign_push"
    UNNAMED_PUSH = "unnamed_push"


class Destination(StrEnum):
    WORDS = "words"
    OPTION = "option"
    REPO = "repo"
    PUSH = "push"
    CLEAR = "clear"


@dataclass(frozen=True, slots=True)
class Classed:
    reason: str
    action: ActionKind | None = None
    destination: Destination = Destination.WORDS
    names: tuple[str, ...] = ()


UNCLASSIFIED = Classed("in no row")
_BARE = Classed("names no command: nothing runs")

_UNGATED = Classed("takes no gated action")
_MERGE = Classed("merges a pull request", action=ActionKind.MERGE)
_APPROVE = Classed("approves a pull request", action=ActionKind.APPROVE)
_POST_NAMED = Classed("posts to a place the words name", action=ActionKind.PUBLIC_POST)
_POST_CHANNEL = Classed(
    "posts to the channel its option names",
    action=ActionKind.PUBLIC_POST,
    destination=Destination.OPTION,
    names=("--channel",),
)
_POST_MR = Classed(
    "posts to the merge request its option names",
    action=ActionKind.PUBLIC_POST,
    destination=Destination.OPTION,
    names=("--mr-url",),
)
_POST_TO_REPO = Classed(
    "posts to the repository named after the verb",
    action=ActionKind.PUBLIC_POST,
    destination=Destination.REPO,
)
_POST_TO_OPTION_REPO = Classed(
    "writes to the repository its option names; with none, to the factory's own project",
    action=ActionKind.PUBLIC_POST,
    destination=Destination.OPTION,
    names=("--repo",),
)
_HOOK_ON_NAMED_PROJECTS = Classed(
    "sets where each project the words name delivers its events",
    action=ActionKind.PUBLIC_POST,
)
_POST_TO_PARENT = Classed(
    "writes under the issue its option names",
    action=ActionKind.PUBLIC_POST,
    destination=Destination.OPTION,
    names=("--parent",),
)
_PUSH = Classed(
    "pushes a branch; the ticket's own branch needs no owner",
    action=ActionKind.FOREIGN_PUSH,
    destination=Destination.PUSH,
)
_REACT = Classed("reacts in Slack", action=ActionKind.PUBLIC_POST)
_OPEN_CARRIER = Classed(
    "pushes a new carrier branch of the factory's own repository and opens its pull request",
    action=ActionKind.FOREIGN_PUSH,
)
_REBUILD_CARRIER = Classed(
    "rebuilds and pushes the carrier branch of the factory's own repository and republishes its receipts",
    action=ActionKind.FOREIGN_PUSH,
)


def _under(group: str, leaves: str) -> list[str]:
    return [f"{group} {leaf}" for leaf in leaves.split("|")]


def _words(text: str) -> list[str]:
    return text.split()


def _rows(row: Classed, *paths: str | list[str]) -> dict[str, Classed]:
    return {path: row for entry in paths for path in ([entry] if isinstance(entry, str) else entry)}


CLI_ROWS: dict[str, Classed] = {
    **_rows(_UNGATED, _under("db_reclaim", "apply|list")),
    **_rows(_UNGATED, "work status", "logs search"),
    **_rows(
        _UNGATED,
        _under("credentials", "check"),
    ),
    **_rows(_POST_NAMED, _under("publish", "pr-body|pr-title|issue-body|comment")),
    **_rows(
        _UNGATED,
        _words(
            "admin agent assess capabilities config cost cost-profile dashboard directive"
            " doctor dogfood dream goal hook info loop loops mcp mutation overlay prompts"
            " recover sessions setup tokens ui worker tool task ci tasks"
            " questions login logout"
        ),
        _words(
            "approval_dial backfill_instance_labels bootstrap_admin box config_setting cost_profile db deployment_mode"
            " e2e env factory_secrets forge_writer github_app grant hand_over_backlog handover health honesty"
            " learnings lifecycle live"
            " loop_cadence loop_directive_set loop_owner loop_preset loop_schedule loop_state"
            " measure_identity_read memory operator_role operators pr_chain queue recipe"
            " repair_self_improve_wedges retention run secrets session shipped_seed standing_goal waiting"
            " workspace worktree"
        ),
        _words(
            "check compilemessages createcachetable create_max_migration_files dbshell diffsettings dumpdata flush"
            " inspectdb loaddata makemessages makemigrations migrate optimizemigration rebase_migration runserver"
            " shell showmigrations sqlflush sqlmigrate sqlsequencereset squashmigrations startapp startproject"
            " test testserver collectstatic findstatic clearsessions remove_stale_contenttypes changepassword"
            " createsuperuser db_worker prune_db_task_results"
        ),
        _words(
            "critic_waiver db_backup db_restore do escapes"
            " loop_directives loop_drain_queue loop_list loop_self_improve loop_slack_answer loops_list"
            " loops_tick boot_converge prompts_list prompts_render provision_declared_notion_routing"
            " retire_foreign_review_requests"
            " safe_kill seed_loops signals snapshot_settings_defaults"
            " ticket_short_describe worker_handover"
        ),
    ),
    **_rows(
        _UNGATED,
        _words(
            "browser checking escapes started_tickets standup outlook followup pending_chat"
            " loop_dispatch review_request_check review_request_groups ticket_backfill_titles"
        ),
        _under("task", "list"),
        _under("asks", "status|list|show"),
        _under("coordinator", "status"),
        _under("intake_skipped", "skipped|preview"),
        _under("decision_model", "compare|evaluate|replay"),
        _under("tasks", "list|claim|work-next"),
        _under("questions", "list"),
        _under("ci", "fetch-errors|fetch-failed-tests|quality-check"),
        _under("tool", "notion-download|to-markdown|analyze-video"),
    ),
    **_rows(
        _UNGATED,
        "followup remind",
        "pending_chat mark-answered",
        "scorecard show",
        "scorecard annotate",
        _under("smoke", "short|start|status"),
        "intake_skipped start",
        "intake_skipped requeue",
    ),
    **_rows(
        _UNGATED,
        _under(
            "asks", "add|raise|file|propose|restate|need|link|ack|withdraw|flag|wait|evidence|verify|import|tick|flush"
        ),
    ),
    **_rows(_UNGATED, _under("mutant_table", "check|justify|measure|show")),
    **_rows(
        _UNGATED,
        _under("notion", "fetch|audit-fetch|comments|query|section show|property get|snapshot|diff"),
        _under("review-request", "check|discover|group-status"),
        _under(
            "review",
            "apply-reviewer-policy|checkout|findings"
            "|list-draft-notes|lock-acquire|lock-status|merge-tree|record-evidence|run|status",
        ),
        _under("slack", "check|listen|status"),
        _under(
            "ticket",
            "show|list|list-clears|critic-findings|context show|attachments|plan|sweep-trend|dead-rows|fold-check"
            "|partial-merge-report|settle-holds|rubric-show",
        ),
    ),
    **_rows(_UNGATED, _under("notion", "setup|whoami|doctor|import-captures")),
    **_rows(
        _POST_NAMED,
        _under("notion", "append|create|replace|section replace|comment post|comment on|comment reply|property set"),
        "mr_reminder send",
        "sendtestemail",
    ),
    **_rows(_UNGATED, "mr_reminder preview", "forge_read", "slack read", "post review-sweep"),
    **_rows(_UNGATED, _under("notify", "send|dm|digest|census|reply")),
    **_rows(_POST_CHANNEL, _under("notify", "post|react"), _under("post", "delete|edit|unreact")),
    **_rows(_POST_MR, "review-request post", "review_request_post"),
    **_rows(_REACT, "slack react"),
    **_rows(_APPROVE, "review approve", "admin_approve"),
    **_rows(_APPROVE, _under("review", "approve-live-post|approve-on-behalf|unapprove")),
    **_rows(_POST_TO_REPO, _under("review", "post-comment|reply-to-discussion")),
    **_rows(_POST_TO_REPO, _under("review", "publish-draft-notes|publish-findings|record|update-note")),
    **_rows(_MERGE, _under("ticket", "merge|clear")),
    **_rows(_OPEN_CARRIER, "landing_round start"),
    **_rows(_REBUILD_CARRIER, "landing_round settle"),
    **_rows(_POST_TO_REPO, "review hand-merge"),
    **_rows(
        _UNGATED,
        _under(
            "ticket",
            "assess-e2e|attach-gaps|backfill-clears|bulk-close|context add|context edit|dod-override"
            "|e2e-bypass|expedite|fix-record-override|fold|integration-review-override|plan-bypass|plan-reaffirm|plan-amend"
            "|plan-reconcile-inflight|reconcile-clears|reconcile-overlay|rework-hold|rubric-grade|rubric-set"
            "|set-target-branch|skip-planning|sweep-begin|sweep-finish|sync-completions|transition|critic-record|return-gaps"
            "|merge-item-waive|rubric-waive|unsettle|wait|record-hand-merge",
        ),
    ),
    **_rows(
        _UNGATED,
        _under(
            "eval",
            "audit|benchmark|page|capture-subagent|changed-scenarios"
            "|corpus grade|corpus list|corpus review-decisions|corpus show|coverage|history|label add"
            "|label nominate|ladder|list|merge-summaries|merged-prs-since|negative-control|parity"
            "|pinned-regressions|prepare-transcript|reachability"
            "|run|set-baseline|skill-command-validity|skill-prose-judge|transcript-replay|verdict-cache merge"
            "|verdict-cache record",
        ),
        _under(
            "pr",
            "check-gates|create|detect-tenant|discharge-pending|ensure-pr|ensure-remote-pr"
            "|merge|publish-review|request-void|void-merge",
        ),
        _under("retro", "finding|gate-failures"),
    ),
    **_rows(_UNGATED, _under("eval", "label review"), _under("pr", "fetch-issue|sweep")),
    **_rows(_POST_TO_OPTION_REPO, _under("pr", "post-test-plan")),
    **_rows(_POST_TO_REPO, _under("ticket", "close|comment|e2e-blocked|pr-description")),
    **_rows(_POST_TO_PARENT, _under("ticket", "create-sub")),
    **_rows(_HOOK_ON_NAMED_PROJECTS, _under("events", "hooks|github-hooks")),
    **_rows(_UNGATED, _under("events", "dead-letters|replay|catch-up")),
    **_rows(
        _POST_TO_REPO,
        _under("review", "resolve-discussion|delete-discussion|delete-draft-note|delete-issue-note"),
    ),
    **_rows(_APPROVE, _under("review", "authorize")),
    **_rows(_PUSH, "push", "fast-push"),
}

_FORGE_READS = _words(
    "issue issue_comments issue_search issue_list_assigned pr_get pr_comments pr_commits pr_checks pr_diff pr_list"
    " my_prs my_merged_prs review_requested repo_get"
)
_ISSUE_POST_FIELDS = ("repo", "issue_url")
_ISSUE_WRITE_VERBS = ("create", "note", "close", "labels")


def _tools(row: Classed, names: str) -> dict[str, Classed]:
    return {f"{MCP_PREFIX}{name}": row for name in names.split()}


_ISSUE_POST = Classed(
    "writes to the issue tracker its fields name",
    action=ActionKind.PUBLIC_POST,
    destination=Destination.OPTION,
    names=_ISSUE_POST_FIELDS,
)


MCP_ROWS: dict[str, Classed] = {
    **_tools(_UNGATED, " ".join(f"{forge}_{kind}" for forge in ("gitlab", "github") for kind in _FORGE_READS)),
    **_tools(_UNGATED, "github_current_user github_pr_author"),
    **_tools(
        _UNGATED,
        "slack_channel_history slack_mentions slack_read_link slack_thread_replies notion_discussions notion_query"
        " notion_page_diff"
        " notion_page_snapshot notion_page_status outlook_events outlook_message outlook_messages"
        " sharepoint_cat sharepoint_list sentry_issue_events sentry_issue_get"
        " sentry_top_issues incoming_event_recent ticket_get ticket_list ticket_search pr_for_ticket question_list"
        " notion_query_mine"
        " task_list review_request_check agent_mailbox_inbox agent_mailbox_wait owner_ask_status owner_ask_show"
        " asks_raise_obligation grant_list secret_write owner_ask_file sentry_issue_resolve",
    ),
    **_tools(
        _UNGATED,
        "command_search config_setting_get config_setting_set factory_figures factory_score factory_signals gate_status"
        " loop_stats telemetry_rows gitlab_current_user gitlab_pr_author sentry_projects"
        " sharepoint_verify_link sharepoint_verify_read_only slack_permalink worktree_status agent_mailbox_peers"
        " agent_mailbox_self agent_mailbox_send notify_user question_answer question_reopen question_dismiss"
        " task_create task_complete task_fail ticket_start ticket_add_repos ticket_visit_phase record_e2e_run"
        " worktree_teardown pr_create escalate coordinator_reply forge_ingest_metrics question_record"
        " ticket_transition",
    ),
    **_tools(Classed("reacts in Slack", action=ActionKind.PUBLIC_POST), "slack_react"),
    **_tools(
        Classed(
            "posts to the channel its field names",
            action=ActionKind.PUBLIC_POST,
            destination=Destination.OPTION,
            names=("channel",),
        ),
        "notify_post",
    ),
    **_tools(
        Classed(
            "writes to the repository its field names; with none, to the factory's own project",
            action=ActionKind.PUBLIC_POST,
            destination=Destination.OPTION,
            names=("repo",),
        ),
        "pr_post_test_plan",
    ),
    **_tools(
        Classed("takes back what the factory bot put in Slack", action=ActionKind.PUBLIC_POST),
        "slack_unreact slack_edit slack_delete",
    ),
    **_tools(
        Classed("writes to a Notion page", action=ActionKind.PUBLIC_POST),
        "notion_comment notion_create notion_replace notion_property_set notion_archive",
    ),
    **_tools(
        Classed(
            "posts to the merge request its field names",
            action=ActionKind.PUBLIC_POST,
            destination=Destination.OPTION,
            names=("mr_url",),
        ),
        "review_request_post",
    ),
    **_tools(
        Classed(
            "edits the title and description of the pull request its field names",
            action=ActionKind.PUBLIC_POST,
            destination=Destination.OPTION,
            names=("pr_url",),
        ),
        "github_pr_update gitlab_pr_update",
    ),
    **_tools(
        Classed(
            "posts to the repository its field names",
            action=ActionKind.PUBLIC_POST,
            destination=Destination.OPTION,
            names=("repo",),
        ),
        "review_post_comment review_post_comments review_reply_to_discussion review_resolve_discussion",
    ),
    **_tools(_APPROVE, "review_approve"),
    **_tools(_MERGE, "ticket_clear"),
    **_tools(
        _ISSUE_POST,
        " ".join(f"{forge}_issue_{verb}" for forge in ("gitlab", "github") for verb in _ISSUE_WRITE_VERBS),
    ),
    **_tools(
        Classed(
            "merges the pull request of the clear its field names",
            action=ActionKind.MERGE,
            destination=Destination.CLEAR,
            names=("clear_id",),
        ),
        "pr_merge",
    ),
}


@dataclass(frozen=True, slots=True)
class CliCall:
    path: str
    row: Classed
    rest: tuple[str, ...]
    classified: bool = True


@dataclass(slots=True)
class _Node:
    row: Classed | None = None
    inherited: Classed | None = None
    children: dict[str, "_Node"] = field(default_factory=dict)


def _tree() -> _Node:
    root = _Node()
    for key, row in CLI_ROWS.items():
        node = root
        for word in key.split():
            node = node.children.setdefault(word, _Node())
        node.row = row
    _inherit(root, None)
    return root


def _inherit(node: _Node, above: Classed | None) -> None:
    node.inherited = above
    for child in node.children.values():
        _inherit(child, node.row or above)


_ROOT = _tree()


def resolve_cli(tokens: Sequence[str]) -> tuple[CliCall, ...]:
    """Every command the words after the program can name, since a flag's next word is a value or a command."""
    reached: dict[tuple[int, int], CliCall] = {}
    visited: set[tuple[int, int]] = set()
    pending: list[tuple[_Node, int, tuple[str, ...]]] = [(_ROOT, 0, ())]
    while pending:
        node, index, path = pending.pop()
        if (id(node), index) in visited:
            continue
        visited.add((id(node), index))
        if node.row is not None and not node.children:
            reached[id(node), index] = CliCall(" ".join(path), node.row, tuple(tokens[index:]))
        elif index >= len(tokens):
            if node is not _ROOT:
                row = node.row or node.inherited
                bare = Classed("names no leaf")
                reached[id(node), index] = CliCall(" ".join(path), row or bare, (), classified=row is not None)
        elif tokens[index].startswith("-"):
            pending.append((node, index + 1, path))
            if "=" not in tokens[index]:
                pending.append((node, index + 2, path))
        elif tokens[index] in node.children:
            pending.append((node.children[tokens[index]], index + 1, (*path, tokens[index])))
        else:
            pending.append((node, index + 1, path))
    if reached:
        return tuple(reached.values())
    named = any(not token.startswith("-") for token in tokens)
    return (CliCall("", UNCLASSIFIED if named else _BARE, (), classified=not named),)


def mcp_row(tool_name: str) -> Classed:
    return MCP_ROWS.get(tool_name, UNCLASSIFIED)
