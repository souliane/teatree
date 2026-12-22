"""MCP twins of the `t3` commands a plugin-loaded skill would otherwise send an agent to a terminal for.

Each handler runs the management command the CLI runs (``run_command``), so its gates and refusals are the
command's own, the two review-thread tools go through the gated review seam, and ``grant_list`` reads the rows
``t3 <overlay> grant list`` prints.
"""

import re
from typing import Any, TypedDict, cast

from asgiref.sync import sync_to_async
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from teatree.core.models.owner_grant import OwnerGrant
from teatree.mcp.review_write_tools import review_reply_to_discussion, review_resolve_discussion
from teatree.mcp.write_tool_run import WriteTool, run_command

_READ_ONLY = ToolAnnotations(read_only_hint=True)
_PROJECT_PATH = re.compile(r"[\w.-]+(?:/[\w.-]+)+")
_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False)


class OwnerCard(TypedDict, total=False):
    """The fields that make a recorded question an owner card; ``decision`` and its facts are required together."""

    decision: str
    checked: list[str]
    why: str
    blocker: str
    options_json: str
    proposed_text: str
    subject_url: str
    subject_title: str
    subject_head: str
    allows_gate: str


async def question_record(question: str, *, card: OwnerCard | None = None, dedupe_marker: str = "") -> dict[str, Any]:
    """Record a question: internal without ``card``, an owner card with one (``t3 <overlay> questions record``).

    A recorded owner grant covering the subject answers it already: read ``grant_list`` first. A card names its
    ``decision`` with the ``checked`` facts, ``why`` and ``blocker``; ``options_json`` is a JSON list of 2 to 4
    ``{"label", "description", "recommended"}`` options, the recommended one first. The same question is never
    asked twice: an open one carrying the same marker comes back unchanged.
    """
    flags = dict(card or {})
    flags["checked"] = list(flags.get("checked") or ())
    return await sync_to_async(
        lambda: {"message": str(run_command("questions", "record", question, dedupe_marker=dedupe_marker, **flags))},
        thread_sensitive=True,
    )()


async def grant_list() -> list[dict[str, Any]]:
    """The owner's recorded grants, newest first: their quote, its source, whether it was found there, and its scope.

    A grant whose quote was not found in its source opens nothing.
    """

    def _grants() -> list[dict[str, Any]]:
        return [
            {
                "id": grant.pk,
                "quote": " ".join(grant.quote.split()),
                "source": grant.source,
                "quote_found": grant.quote_found,
                "gates": list(grant.gates),
                "subject": grant.subject,
                "recorded_by": grant.recorded_by,
                "said_at": grant.said_at.isoformat(),
            }
            for grant in OwnerGrant.objects.all()
        ]

    return await sync_to_async(_grants, thread_sensitive=True)()


async def ticket_transition(ticket_id: int, transition: str, *, reason: str = "") -> dict[str, Any]:
    """Run one named FSM transition on a ticket, refused as ``t3 <overlay> ticket transition`` refuses it.

    ``reason`` says why, in your own words: ``put_on_hold`` requires it and records it with the caller.
    """
    return await sync_to_async(
        lambda: cast("dict[str, Any]", run_command("ticket", "transition", ticket_id, transition, reason=reason)),
        thread_sensitive=True,
    )()


async def notify_post(channel: str, text: str, *, thread_ts: str = "") -> dict[str, Any]:
    """Post to a Slack channel or a colleague as ``t3 <overlay> notify post`` does: the on-behalf gate decides.

    The owner's own DM goes through ``notify_user`` instead.
    """
    return await sync_to_async(
        lambda: {"message": str(run_command("notify", "post", channel=channel, text=text, thread_ts=thread_ts))},
        thread_sensitive=True,
    )()


async def pr_post_test_plan(mr_iid: int, *, repo: str = "", title: str = "Test Plan", body: str = "") -> dict[str, Any]:
    """Post a test plan note on the merge request, as ``t3 <overlay> pr post-test-plan`` does.

    Its ``posted_url`` is what ``record_e2e_run`` takes. Files to upload stay with the command on the machine that
    holds them; pictures uploaded to the merge request on the forge count once their links are in ``body``.
    """
    if repo and (_PROJECT_PATH.fullmatch(repo) is None or ".." in repo.split("/")):
        msg = f"pr_post_test_plan refused: {repo!r} is not a project path (group/project)."
        raise ToolError(msg)
    return await sync_to_async(
        lambda: cast("dict[str, Any]", run_command("pr", "post-test-plan", mr_iid, repo=repo, title=title, body=body)),
        thread_sensitive=True,
    )()


CLI_TWIN_TOOLS: tuple[WriteTool, ...] = (
    WriteTool(
        "question_record",
        question_record,
        _WRITE,
        "call_command('questions', 'record', …) — owner-decision allowlist + dedupe marker",
    ),
    WriteTool("grant_list", grant_list, _READ_ONLY, ""),
    WriteTool(
        "ticket_transition",
        ticket_transition,
        _WRITE,
        "call_command('ticket', 'transition', …) — allowed-transition list + FSM conditions",
    ),
    WriteTool(
        "notify_post",
        notify_post,
        _WRITE,
        "call_command('notify', 'post', …) — OnBehalfSlackEgress on-behalf + send-proxy gates",
    ),
    WriteTool(
        "pr_post_test_plan",
        pr_post_test_plan,
        _WRITE,
        "call_command('pr', 'post-test-plan', …) — blocked-body + leak gates + on-behalf approval",
    ),
    WriteTool(
        "review_reply_to_discussion",
        review_reply_to_discussion,
        _WRITE,
        "teatree.mcp.review_seam (ReviewService.reply_to_discussion; on-behalf gate, own-MR carve-out)",
    ),
    WriteTool(
        "review_resolve_discussion",
        review_resolve_discussion,
        _WRITE,
        "teatree.mcp.review_seam (ReviewService.resolve_discussion; on-behalf gate, own-MR carve-out)",
    ),
)
