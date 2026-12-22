"""Teatree-own MCP write tools — each handler calls the seam the `t3` CLI calls.

The structural rule (BLUEPRINT § Per-service declared tool groups): an MCP
write handler never touches a transport (glab argv, raw httpx, slack_sdk)
directly — it calls the exact seam the corresponding ``t3`` command calls, so
every gate (shipping-phase FSM, sanctioned-merge keystone, live-post approval,
on-behalf verdict, leak guards, close-trailer scrub) fires
identically on both surfaces. Command-shaped writes go through
``django.core.management.call_command`` — the literal CLI code path — and the
review posts go through the :mod:`teatree.mcp.review_seam` registration seam.

The single :data:`_TOOLS` descriptor table is the one source that
:data:`TOOL_SEAMS` and :func:`register_callables` both derive from — a tool's own docstring
is its description, so adding a tool is one table edit. The
transport-boundary fitness test (``tests/teatree_mcp/test_transport_boundary.py``)
pins both the seam-map coverage and the no-transport-import rule.

Gate-satisfier commands (``review approve-on-behalf``, ``review
approve-live-post``, ``ticket e2e-bypass``, DB-refresh approvals) are deliberately
NOT exposed as tools — exposing them would let the agent self-approve (maker≠checker).
"""

from typing import Any, cast

from asgiref.sync import sync_to_async
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools.base import Tool as RegisteredTool
from mcp.server.mcpserver.utilities.func_metadata import ArgModelBase
from mcp.types import ToolAnnotations
from pydantic import ConfigDict

from teatree.agents.coordinator_escalation import escalate
from teatree.agents.live_mailbox_client import MailboxClient
from teatree.config.setting_taxonomy import owner_only_reason
from teatree.core.invocation_cwd import from_here
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.owner_decision import OWNER_QUESTION_ROUTE
from teatree.core.modelkit.task_failure_taxonomy import AGENT_ABANDONED_PREFIX
from teatree.core.models import Task
from teatree.core.models.task_attempt_settlement import complete_unless_unsettled
from teatree.core.notify import NotifyKind, notify_user_outcome
from teatree.core.notify_types import NotifyOptions, NotifyOutcome
from teatree.mcp.access import FORGES
from teatree.mcp.cli_twin_tools import CLI_TWIN_TOOLS
from teatree.mcp.coordinator_reply_tool import coordinator_reply
from teatree.mcp.question_answer_tool import QUESTION_TOOLS
from teatree.mcp.review_write_tools import _review_approve, _review_post_comment, _review_post_comments, _ticket_clear
from teatree.mcp.ticket_repos_tool import ticket_add_repos
from teatree.mcp.ticket_start_tool import ticket_start
from teatree.mcp.write_tool_run import WRITE as _WRITE
from teatree.mcp.write_tool_run import WriteTool, run_command, run_emitting_command

_READ_ONLY = ToolAnnotations(read_only_hint=True)
_DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True)


# Reviewed carve-out: fields whose NAME matches the delegation/allowlist
# heuristics the conformance test walks (``*allowlist``, ``*_threshold``…) but whose
# EFFECT is an ordinary local-maintenance / quality tuning knob, NOT an authorization,
# an intake/egress boundary, or an autonomy-posture change — so the MCP surface may set
# them. The conformance test
# (``tests/teatree_mcp/test_write_tools_refusals.py``) fails CLOSED if a heuristic-matched
# field is in NEITHER this set NOR :data:`~teatree.config.SAFETY_POSTURE_KEYS`, so adding a
# new authorization-shaped field forces an explicit reviewed classification here or there.
MCP_SETTABLE_OK: frozenset[str] = frozenset()


def refuse_reason(key: str) -> str:
    """Why the MCP surface refuses to set *key* (empty string = allowed).

    Delegates to the ONE governance predicate: this surface is unattended by
    definition, so every key an owner has to decide is refused here. Re-deriving the lanes
    locally is how the same question comes to have two answers.
    """
    return owner_only_reason(key)


async def _pr_create(ticket: str, *, title: str = "") -> dict[str, Any]:
    """Create the ticket's PR through the full ship-gate chain.

    Wraps ``t3 <overlay> pr create <ticket> --sync`` in-process: the shipping
    gate (testing + reviewing phases visited), visual QA, the title/description
    validator, ticket-URL injection, PR-budget and debt-delta gates all run. A
    blocked gate returns the structured failure naming the missing evidence.
    """
    return await sync_to_async(
        lambda: cast("dict[str, Any]", run_command("pr", "create", ticket, title=title, sync=True)),
        thread_sensitive=True,
    )()


async def _pr_merge(clear_id: int) -> dict[str, Any]:
    """Execute the sanctioned keystone merge for an issued MergeClear.

    Wraps ``t3 <overlay> ticket merge <clear_id>``: re-reads the CLEAR, verifies
    live head SHA == reviewed sha, live required-checks green, not-draft,
    maker≠checker, substrate hold — then performs the SHA-bound squash merge and
    records MergeAudit + FSM advance. The CLEAR comes from ``ticket_clear``, built from a different reviewer's verdict.
    """
    return await sync_to_async(
        lambda: cast("dict[str, Any]", run_command("ticket", "merge", str(clear_id))),
        thread_sensitive=True,
    )()


async def _ticket_visit_phase(ticket: str, phase: str, *, agent_id: str = "") -> dict[str, Any]:
    """Record a lifecycle phase visit for the ticket (pk / issue number / URL).

    Same normalization and phase gates as ``t3 <overlay> lifecycle visit-phase``
    (review context and reviewer attestation on
    ``reviewing``; a passing ``run tests`` at each checkout's current head on
    ``testing``); an illegal transition reports the resulting state loudly.
    """
    return await sync_to_async(
        lambda: {"message": str(run_command("lifecycle", "visit-phase", ticket, phase, agent_id=agent_id))},
        thread_sensitive=True,
    )()


class _RecordE2eRunInput(ArgModelBase):
    model_config = ConfigDict(title="_record_e2e_runArguments")

    ticket: str
    spec: str = ""
    result: str = "green"
    head_sha: str = ""
    posted_url: str = ""
    target: str = "unknown"
    tenant: str = ""


async def _record_e2e_run(**arguments: str) -> dict[str, Any]:
    """Record the mandatory-E2E attestation for the ticket.

    Wraps ``t3 <overlay> lifecycle record-e2e-run``. A green run recorded
    without the ``posted_url`` that ``pr_post_test_plan`` returned does NOT
    satisfy the gate. The note is read back first: it must be this ticket's
    posted test plan and name ``head_sha``. ``target`` is where the run executed
    (``local``, ``qa``, ``dev`` or ``stack``); the Definition-of-Done gate counts
    only ``local``, ``qa`` and ``dev``.
    """
    request = _RecordE2eRunInput(**arguments)
    flags = (
        "--spec",
        request.spec,
        "--result",
        request.result,
        "--head-sha",
        request.head_sha,
        "--posted-url",
        request.posted_url,
        "--target",
        request.target,
        "--tenant",
        request.tenant,
    )
    return await sync_to_async(
        lambda: cast("dict[str, Any]", run_command("lifecycle", "record-e2e-run", request.ticket, *flags)),
        thread_sensitive=True,
    )()


async def _config_setting_set(key: str, value: str) -> dict[str, Any]:
    """Set a plain config setting (JSON value) — safety-gate keys are refused.

    Wraps ``t3 <overlay> config_setting set`` (same registry validation, same
    canonical-value storage). Gate keys (``*_gate_enabled``, ``require_*``,
    feature flags, cold-hook wires, registry rows, and the cold-read leak-scrub
    lists / fail-open switch / agent-routing tables) are refused: flipping a
    safety gate — or emptying a leak-scrub list — stays a human/CLI act. Refused
    ALSO by declared EFFECT: the :data:`~teatree.config.SAFETY_POSTURE_KEYS`
    delegation / authorization / fail-closed-allowlist fields (e.g.
    ``send_proxy_allowlist``) whose write
    IS the authorization, which no name-glob would catch.
    """
    if reason := refuse_reason(key):
        msg = f"refused: {key} is not MCP-settable ({reason})"
        raise ToolError(msg)

    def _set() -> dict[str, Any]:
        run_command("config_setting", "set", key, value)
        return {"ok": True, "key": key}

    return await sync_to_async(_set, thread_sensitive=True)()


async def _task_create(
    ticket: int,
    *,
    phase: str = "",
    reason: str = "",
    kind: str = "",
) -> dict[str, Any]:
    """Enqueue the next-phase task for a ticket — the MCP mirror of ``tasks create``.

    Wraps ``t3 <overlay> tasks create <ticket> --phase … --reason …`` so the
    dispatch-quote gate wiring keeps its semantics. A missing/blank phase, empty
    reason, or unknown ticket surfaces the command's own message as a structured
    error (``run_command`` converts the command's ``SystemExit`` so the tool
    call is never killed).
    """
    return await sync_to_async(
        lambda: {
            "ok": True,
            **cast(
                "dict[str, Any]",
                run_command("tasks", "create", ticket, phase=phase, reason=reason, kind=kind),
            ),
        },
        thread_sensitive=True,
    )()


async def _notify_user(text: str, *, kind: str = "info", idempotency_key: str, thread_ts: str = "") -> dict[str, Any]:
    """Send a bot→user DM through the audited notify egress.

    Wraps :func:`teatree.core.notify.notify_user_outcome` — the single notification
    egress with the send-proxy, the BotPing idempotency ledger, and the own-DM
    never-lockout carve-out. Pass a stable ``idempotency_key`` so a retry under
    the same key is a no-op rather than a duplicate DM.

    ``kind`` is ``answer`` or ``info``. ``question`` is refused with
    :data:`~teatree.core.modelkit.owner_decision.OWNER_QUESTION_ROUTE`: an owner
    question is recorded with its decision and checked facts, never sent as a DM.
    An unknown kind is refused with the valid set named, never a bare enum traceback.

    A non-delivery ALWAYS names itself: ``reason`` is the machine-readable
    :class:`~teatree.core.notify.NotifyReason` (``no_messaging_backend``,
    ``no_user_id``, ``delivery_failed``, …) and ``detail``
    the human sentence. With a bare ``sent=false`` the caller could not tell one
    non-delivery from another.

    Every call here is a DIRECTLY REQUESTED DM: this surface is reachable only from
    an agent's deliberate tool call, never from a recurring alarm site, so the
    push/pull registry does not withhold it. Without that, a one-off message about
    one merge request read as an unregistered alarm and was recorded rather than
    delivered. An alarm still earns its DM by registering in
    :data:`~teatree.core.modelkit.dm_channel_policy.PUSH_SIGNALS`.

    ``channel``, ``ts`` and ``permalink`` name the Slack message; a permalink carrying
    ``thread_ts`` means it was posted as a reply in that thread, not at the DM root.

    Treat any ``reason`` other than ``already_sent`` as the owner NOT having been told.
    """
    try:
        kind_value = NotifyKind(kind)
    except ValueError:
        valid = " | ".join(member.value for member in NotifyKind if member is not NotifyKind.QUESTION)
        msg = f"invalid kind {kind!r} — valid kinds: {valid}. {OWNER_QUESTION_ROUTE}"
        raise ToolError(msg) from None
    if kind_value is NotifyKind.QUESTION:
        raise ToolError(OWNER_QUESTION_ROUTE)

    def deliver() -> NotifyOutcome:
        from teatree.agents.invoking_ticket import resolve_invoking_ticket

        ticket = resolve_invoking_ticket()
        return notify_user_outcome(
            text,
            kind=kind_value,
            idempotency_key=idempotency_key,
            audience=NotifyAudience.ADMIN_DELIVERY,
            options=NotifyOptions(
                requested_push=True, ticket_id=ticket.pk if ticket is not None else None, thread_ts=thread_ts
            ),
        )

    outcome = await sync_to_async(deliver, thread_sensitive=True)()
    landed = outcome.sent and bool(outcome.ts)
    return {
        "ok": landed,
        "sent": landed,
        "idempotency_key": idempotency_key,
        "reason": outcome.reason.value,
        "detail": outcome.detail if landed or not outcome.sent else "reported sent with no Slack message ts",
        "channel": outcome.channel,
        "ts": outcome.ts,
        "permalink": outcome.permalink,
    }


async def _task_complete(task_id: int, *, result_artifact_path: str = "") -> dict[str, Any]:
    """Complete a loop task — records the phase visit and advances the ticket FSM."""

    def _complete() -> dict[str, Any]:
        task = Task.objects.get(pk=task_id)
        unsettled = complete_unless_unsettled(task, result_artifact_path=result_artifact_path)
        return {"ok": not unsettled, "task_id": task_id, "status": task.status, "error": unsettled}

    return await sync_to_async(_complete, thread_sensitive=True)()


async def _task_fail(task_id: int, reason: str = "") -> dict[str, Any]:
    """Fail a loop task as a third party, without advancing the ticket FSM — see ``task_claim.fail``.

    Its checkout claim is released only once the holder is confirmed dead, otherwise the holder's
    own unwind releases it. Always pass a ``reason`` naming WHY it failed: the task listing and the
    ticket card show it, and an omitted one is recorded as agent_abandoned rather than left blank.
    """

    def _fail() -> dict[str, Any]:
        task = Task.objects.get(pk=task_id)
        # An agent that names nothing still leaves a cause behind — the board
        # must never show a FAILED task whose reason is blank.
        task.fail(
            reason=reason.strip() or f"{AGENT_ABANDONED_PREFIX}agent failed the task without giving a reason",
            by_holder=False,
        )
        return {"ok": True, "task_id": task_id, "status": task.status, "failure_kind": task.failure_kind}

    return await sync_to_async(_fail, thread_sensitive=True)()


async def _worktree_teardown(path: str, *, force: bool = False) -> str:
    """Tear down the ticket workspace *path* resolves to (bounded-duration; provisioning stays CLI).

    Wraps ``t3 <overlay> workspace teardown``, which resolves the ticket from
    *path* and tears down every worktree in that ticket's workspace — the FSM
    transition plus the cleanup runner with its liveness, dirty-tree, and
    unpushed-commit guards (a dirty tree without ``force`` refuses).
    """
    checkout = from_here(path)
    return await sync_to_async(
        lambda: str(run_command("workspace", "teardown", path=checkout, force=force)),
        thread_sensitive=True,
    )()


async def _review_request_check(mr_url: str) -> dict[str, Any]:
    """Peek POST-or-SUPPRESS for a review-request without taking a claim.

    Wraps ``t3 review-request check``: reads the live review channel with the
    same token the post would use so a duplicate (agent re-post or a manual
    out-of-band post) is detected. Decision-only — takes NO durable claim, so it
    can never wedge a later real post. The caller MUST abort on ``suppress``.
    """
    return await sync_to_async(
        lambda: cast("dict[str, Any]", run_command("review_request_check", "--mr-url", mr_url)),
        thread_sensitive=True,
    )()


async def _review_request_post(
    mr_url: str,
    approver: str,
    *,
    ticket_id: str = "",
    head_sha: str = "",
) -> dict[str, Any]:
    """Post a review request through the factory's own review gates + dedup + on-behalf approval.

    Wraps ``t3 review-request post``, bound to the merge request's live head (*head_sha* is the caller's view
    of it): a draft, a held work group and a merge request not proven ours are refused first; then the factory's own
    review of that head (no hold at it, a reviewed ticket when one owns the merge request, a ``merge_safe``
    review bound to that exact head), no hold note left standing (the clean review takes one over) and its title
    and first line passing the overlay's check (a failing title is rewritten first), then the live-channel dedup
    claim, then the
    on-behalf approval (no recorded, unconsumed, exactly-scoped approval ⇒ ``refused`` with the
    ``t3 review approve-on-behalf`` remediation and the orphan claim rolled back), then the post.
    A missing anti-vacuity attestation holds nothing: its attesting review is queued. Returns
    ``action`` = post | draft | suppress | refused; ``refused`` names what the request waits for.
    """
    return await sync_to_async(
        lambda: run_emitting_command(
            "review_request_post",
            "--mr-url",
            mr_url,
            "--approver",
            approver,
            "--ticket-id",
            ticket_id,
            "--head-sha",
            head_sha,
        ),
        thread_sensitive=True,
    )()


async def _escalate(kind: str, message: str) -> dict[str, Any]:
    """Ask the coordinator for help from a running task; the request waits for its answer, then reaches the owner.

    ``kind`` is ``internal`` or the decision you need: credentials, money_or_plan, public_post, irreversible,
    architecture (those five may come to the owner as a question once nobody answers in time), or product_scope.
    ``message`` is the one question, in plain words. Writes one internal request and tells a live coordinator,
    else resumes the thread's coordinator task; it never acts for you. A repeat of the same call returns the same
    request. The answer arrives in your mailbox. The answering phase cannot call this.
    """
    client = MailboxClient.from_env()
    if client is None:
        msg = "escalate is for a task bound to a live mailbox"
        raise ToolError(msg)
    return dict(await escalate(client, kind=kind, message=message))


_TOOLS: tuple[WriteTool, ...] = (
    WriteTool(
        "pr_create",
        _pr_create,
        _WRITE,
        "call_command('pr', 'create', …, sync=True) — full ship-gate chain",
    ),
    WriteTool(
        "pr_merge",
        _pr_merge,
        _DESTRUCTIVE,
        "call_command('ticket', 'merge', <clear_id>) — sanctioned keystone merge",
    ),
    WriteTool(
        "ticket_visit_phase",
        _ticket_visit_phase,
        _WRITE,
        "call_command('lifecycle', 'visit-phase', …) — phase gates",
    ),
    WriteTool(
        "ticket_start",
        ticket_start,
        _WRITE,
        "core.answering.admin_message_start — approve_start_once + begin_planning, on the admin's stored Slack message",
    ),
    WriteTool(
        "ticket_add_repos",
        ticket_add_repos,
        _WRITE,
        "core.intake.repo_expansion.expand_in_flight — record_ticket_repos by the caller, then a worker checkout job",
    ),
    WriteTool(
        "record_e2e_run",
        _record_e2e_run,
        _WRITE,
        "call_command('lifecycle', 'record-e2e-run', …) — e2e attestation",
        input_model=_RecordE2eRunInput,
    ),
    WriteTool(
        "config_setting_set",
        _config_setting_set,
        _WRITE,
        "call_command('config_setting', 'set', …) + gate-key refuse list",
    ),
    WriteTool(
        "task_create",
        _task_create,
        _WRITE,
        "call_command('tasks', 'create', …) — dispatch-quote gate wiring",
    ),
    WriteTool(
        "task_complete",
        _task_complete,
        _WRITE,
        "teatree.core.models.Task.complete",
    ),
    WriteTool(
        "task_fail",
        _task_fail,
        _DESTRUCTIVE,
        "teatree.core.models.Task.fail",
    ),
    WriteTool(
        "notify_user",
        _notify_user,
        _WRITE,
        "teatree.core.notify.notify_user_outcome — send-proxy + BotPing audit + own-DM carve-out",
    ),
    WriteTool(
        "worktree_teardown",
        _worktree_teardown,
        _DESTRUCTIVE,
        "call_command('workspace', 'teardown', …) — liveness/dirty guards",
    ),
    WriteTool(
        "review_post_comment",
        _review_post_comment,
        _WRITE,
        "teatree.mcp.review_seam (ReviewService.post_comment; live posts gated)",
    ),
    WriteTool(
        "review_post_comments",
        _review_post_comments,
        _WRITE,
        "teatree.mcp.review_seam (ReviewService.post_comments; one envelope, live posts gated)",
    ),
    WriteTool(
        "review_approve",
        _review_approve,
        _WRITE,
        "teatree.mcp.review_seam (run_operator_action; the operator's recorded consent and own grant)",
    ),
    WriteTool(
        "ticket_clear",
        _ticket_clear,
        _WRITE,
        "call_command('ticket', 'clear', …) — fields of a different reviewer's recorded verdict at the head",
    ),
    WriteTool(
        "review_request_check",
        _review_request_check,
        _READ_ONLY,
        "",
    ),
    WriteTool(
        "review_request_post",
        _review_request_post,
        _WRITE,
        "call_command('review_request_post') — own clean review at the head + dedup + on-behalf approval",
    ),
    WriteTool(
        "escalate",
        _escalate,
        _WRITE,
        "core.answering.escalation.record_request — one internal request row, delivery only",
    ),
    WriteTool(
        "coordinator_reply",
        coordinator_reply,
        _WRITE,
        "agents.owner_answer.post_owner_answer — the one poster, once per message, owner-facing checks",
    ),
    *QUESTION_TOOLS,
    *CLI_TWIN_TOOLS,
)

# The forge/slack write tools live in the sibling service modules (registered
# conditionally on their `Service` declaration), but their seams are declared here
# so the transport-boundary fitness test pins EVERY write tool's seam in one map.
_NOTION_WRITE_SEAM = "cli.notion_write_service.NotionWrites via the services_notion seam — WriteGuard + approval"
_FORGE_WRITE_SEAMS: dict[str, str] = {
    "issue_create": "code_host_from_overlay().create_issue via the leak scrub + send-proxy",
    "issue_note": "core.issue_hygiene.record_issue_note — purpose routing + self-author guard + leak scrub",
    "issue_close": "core.issue_hygiene.close_with_rationale — self-author guard + leak scrub + delivery check",
    "issue_labels": "core.issue_hygiene.label_own_issue — self-author guard + leak scrub",
    "pr_update": "the publish pr-title and pr-body commands — MrTextWriter.owned, overlay check, read back and rescan",
}
_CROSS_MODULE_SEAMS: dict[str, str] = {
    "slack_react": "OnBehalfSlackEgress.react — send-proxy + on-behalf gate + notify receipt",
    "slack_unreact": "OwnMessageEgress.remove_own_reaction — the bot's own reaction only, gated, audited, read back",
    "slack_edit": "OwnMessageEgress.change_own — the bot's own message only, old text audited first, gated",
    "slack_delete": "OwnMessageEgress.change_own — the bot's own message only, old text audited first, gated",
    **{f"{forge}_{write}": seam for forge in FORGES for write, seam in _FORGE_WRITE_SEAMS.items()},
    "notion_replace": _NOTION_WRITE_SEAM,
    "notion_create": _NOTION_WRITE_SEAM,
    "notion_comment": _NOTION_WRITE_SEAM,
    "notion_archive": _NOTION_WRITE_SEAM,
    "notion_property_set": _NOTION_WRITE_SEAM,
    "sentry_issue_resolve": "SentryClient.resolve_issue — only an issue whose pull requests hold a merged fix",
}

TOOL_SEAMS: dict[str, str] = {tool.name: tool.seam for tool in _TOOLS if tool.seam} | _CROSS_MODULE_SEAMS


def constructor_tools() -> list[RegisteredTool]:
    return [tool.native_tool() for tool in _TOOLS if tool.input_model is not None]


def register_callables(server: MCPServer) -> None:
    # Teatree-own write tools register UNCONDITIONALLY (unlike the fail-closed
    # per-service groups): each wraps a `t3` CLI seam that is itself gate-guarded
    # and no-ops safely when its backend is absent, so a service declaration is
    # not their fail-closed lever — the wrapped seam is.
    for tool in _TOOLS:
        if tool.input_model is None:
            server.add_tool(tool.handler, name=tool.name, annotations=tool.annotations)
