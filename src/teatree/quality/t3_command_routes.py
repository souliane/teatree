"""Which `t3` commands a skill may name, and how: by their MCP tool, or kept on the command for a stated reason.

`t3` is optional: a skill an agent reads on a laptop reaches the factory through its MCP server alone, and the
command is for a person to call by hand. So every `t3` invocation a skill names is either served by an MCP tool the
skill names first (:data:`T3_MCP_COVERED`), or stays a command for one of the :class:`CliOnly` reasons
(:data:`T3_CLI_ONLY`). An invocation in neither map is a finding of the skill-cli-ratchet.

Keys are overlay-free ``<group>`` or ``<group> <verb>`` words: an invocation with an overlay word, a named overlay or
none reads the same key, such as ``ticket merge``. A ``<group> <verb>`` key overrides its group's key.
"""

import enum
import re
from collections.abc import Mapping
from itertools import pairwise


class CliOnly(enum.StrEnum):
    CHECKOUT = (
        "acts on the checkout, containers or database of the machine it runs on, which the factory's remote MCP "
        "server cannot reach: an agent hands that work to the factory with `mcp__teatree__task_create`"
    )
    INSTALL = "installs, updates or diagnoses the `t3` command itself"
    CONSENT = "records a person's own consent, waiver or grant, which no agent may hold"
    FACTORY_HOST = "the factory's own operating interface, run in a session on the factory host"
    TOOL_GAP = "a factory write no MCP tool serves yet, so it runs on the factory host until its tool exists"


#: ``<group> <verb>`` pairs an MCP tool serves -> that tool. A skill names the tool first; the command may follow as
#: the optional by-hand form.
T3_MCP_COVERED: Mapping[str, str] = {
    "config_setting get": "config_setting_get",
    "config_setting set": "config_setting_set",
    "grant list": "grant_list",
    "lifecycle record-e2e-run": "record_e2e_run",
    "lifecycle visit-phase": "ticket_visit_phase",
    "notify dm": "notify_user",
    "notify post": "notify_post",
    "notify react": "slack_react",
    "notify send": "notify_user",
    "notion comment": "notion_comment",
    "notion create": "notion_create",
    "notion property": "notion_property_set",
    "notion query": "notion_query",
    "notion replace": "notion_replace",
    "post delete": "slack_delete",
    "post edit": "slack_edit",
    "post unreact": "slack_unreact",
    "pr create": "pr_create",
    "pr post-test-plan": "pr_post_test_plan",
    "questions answer": "question_answer",
    "questions answer-as-owner": "question_answer",
    "questions list": "question_list",
    "questions record": "question_record",
    "review approve": "review_approve",
    "review post-comment": "review_post_comment",
    "review reply-to-discussion": "review_reply_to_discussion",
    "review resolve-discussion": "review_resolve_discussion",
    "review-request check": "review_request_check",
    "review-request post": "review_request_post",
    "slack react": "slack_react",
    "tasks complete": "task_complete",
    "tasks create": "task_create",
    "tasks list": "task_list",
    "ticket clear": "ticket_clear",
    "ticket comment": "gitlab_issue_note",
    "ticket list": "ticket_list",
    "ticket merge": "pr_merge",
    "ticket show": "ticket_get",
    "ticket transition": "ticket_transition",
    "workspace teardown": "worktree_teardown",
    "worktree status": "worktree_status",
    "worktree teardown": "worktree_teardown",
}

_CHECKOUT_GROUPS = "browser ci db e2e env fast-push mutation push run ship test tool workspace worktree"
_INSTALL_GROUPS = "config doctor info mcp overlay secrets setup update"
_FACTORY_HOST_GROUPS = (
    "admin agent assess checking cost daily directive do dogfood dream eval events followup full-status gate"
    " handover health honesty lifecycle logs loop loops mode notify notion post pr prompts publish questions recover"
    " retention retro review review-request sessions skill-preamble slack task tasks ticket tokens ui waiting wip work"
    " worker"
)

T3_CLI_ONLY: Mapping[str, CliOnly] = {
    **dict.fromkeys(_CHECKOUT_GROUPS.split(), CliOnly.CHECKOUT),
    **dict.fromkeys(_INSTALL_GROUPS.split(), CliOnly.INSTALL),
    **dict.fromkeys(_FACTORY_HOST_GROUPS.split(), CliOnly.FACTORY_HOST),
    **dict.fromkeys(
        (
            "pr ensure-pr",
            "pr ensure-remote-pr",
            "pr check-gates",
            "pr detect-tenant",
            "review checkout",
            "review merge-tree",
            "lifecycle record-anti-vacuity",
            "lifecycle record-review-context",
        ),
        CliOnly.CHECKOUT,
    ),
    **dict.fromkeys(
        (
            "review approve-on-behalf",
            "review approve-live-post",
            "review authorize",
            "ticket e2e-bypass",
            "ticket dod-override",
            "grant record",
            "grant repair",
        ),
        CliOnly.CONSENT,
    ),
    **dict.fromkeys(("notion doctor", "notion setup", "notion whoami"), CliOnly.INSTALL),
    **dict.fromkeys(
        (
            "questions coordinate",
            "questions apply-recorded",
            "ticket plan",
            "review record",
            "directive capture",
            "live",
        ),
        CliOnly.TOOL_GAP,
    ),
}

#: A reference file only a session on the factory host opens: its `t3` steps are the factory's own interface.
FACTORY_HOST_FILE_RE = re.compile(r"(?:^|/)factory-host[^/]*\.md$")
#: Words that name the installation's overlay rather than a command group.
_OVERLAY_WORDS = frozenset({"teatree"})
_BARE_WORD_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_SHELL_COMMENT_RE = re.compile(r"\s#")
_STRIP_CHARS = "`'\",.();:"
_WORDS_SCANNED = 6
#: ``t3`` as a command word: never a skill reference (``t3:code``, ``/t3:ship``) or a path segment.
T3_INVOCATION_RE = re.compile(r"(?<![\w/:.-])t3(?=[ \t])")


def command_words(after_t3: str) -> list[str]:
    """The bare words after ``t3`` and its overlay word, up to the first flag, value or shell comment."""
    tokens = [token.strip(_STRIP_CHARS) for token in _SHELL_COMMENT_RE.split(after_t3, maxsplit=1)[0].split()]
    while tokens and (tokens[0] in _OVERLAY_WORDS or (tokens[0].startswith("<") and tokens[0].endswith(">"))):
        tokens = tokens[1:]
    words: list[str] = []
    for token in tokens[:_WORDS_SCANNED]:
        if not _BARE_WORD_RE.match(token):
            break
        words.append(token)
    return words


def covered_pairs(words: list[str]) -> list[str]:
    """Every adjacent word pair an MCP tool serves, so a flag or value between the words never hides one."""
    return [pair for first, second in pairwise(words) if (pair := f"{first} {second}") in T3_MCP_COVERED]


def cli_only_reason(words: list[str]) -> CliOnly | None:
    """Why the command these words name stays a command, or ``None`` when no reason is recorded for it."""
    if not words:
        return None
    return T3_CLI_ONLY.get(" ".join(words[:2])) or T3_CLI_ONLY.get(words[0])
