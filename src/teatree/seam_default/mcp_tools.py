"""The Notion capture/diff capability as tools on the teatree MCP server.

An agent working from a Notion spec has to know whether the page moved under it,
and answering that by shelling out costs a subprocess and a parse of prose meant
for a person. These two tools drive the same seams ``t3 teatree notion``
drives, so neither surface can answer differently from the other.

Both return structured data rather than the HTML report: the renderer exists for
a human reading a diff, and an agent handed markup has to parse back out of it to
learn which blocks moved.
"""

from datetime import UTC, datetime

from asgiref.sync import sync_to_async
from django.db import DatabaseError
from django.utils import timezone
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from teatree.backends.notion.credentials import build_notion_client
from teatree.backends.notion.errors import NotionError, normalize_object_id
from teatree.backends.types import Service
from teatree.core.overlay import McpTool, McpToolGroup
from teatree.mcp.access import ToolAccess, ToolClass, asked_by_signed_in_person, current_caller
from teatree.notion_snapshot.capture import CaptureRunPayload, PageCapture, capture_tree
from teatree.notion_snapshot.report import DiffRunPayload, build_diff_run
from teatree.notion_snapshot.store import SnapshotStoreError, default_store
from teatree.notion_snapshot.timespec import TimeSpecError, resolve_window
from teatree.ops.models.operator import Operator
from teatree.ops.models.owner_ask import OwnerAskError
from teatree.outlook import outlook_tools
from teatree.owner_asks.filing import FileReceipt
from teatree.owner_asks.obligations import SessionDeferral, raise_session_deferral
from teatree.owner_asks.recording import file_selected
from teatree.owner_asks.report import AskDetail, StatusDocument, build, detail
from teatree.secret_store import secret_tools
from teatree.types import RawAPIDict
from teatree.user_secrets import personal_notion, personal_slack
from teatree.user_secrets.personal_access import operator_of

_READ_ONLY = ToolAnnotations(read_only_hint=True)
_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False)
_ADMIN = ToolAccess(ToolClass.ADMIN_ONLY)
_ADMIN_OR_RUN = ToolAccess(ToolClass.ADMIN_ONLY, served_to_runs=True)
_OWN_ACCOUNT = ToolAccess(ToolClass.READ_ANY)

# What `notion_page_snapshot` mutates is the local capture history, and the seam it
# mutates it through is the one `t3 teatree notion snapshot` calls — so neither
# surface can record a capture the other would not.
_CAPTURE_SEAM = "notion_snapshot.capture.capture_tree — the seam `t3 teatree notion snapshot` calls"

# mcp forwards only a ToolError's text; any other exception reaches the caller as a bare
# "Error executing tool", which would hide the refusal these tools exist to explain.
_REFUSALS = (SnapshotStoreError, TimeSpecError, NotionError)
_ASK_REFUSALS = (OwnerAskError, DatabaseError)
_OBLIGATION_SEAM = "owner_asks.obligations.raise_session_deferral — the seam the session `raise` verb calls"

INSTRUCTIONS = (
    "- notion_page_diff(page, since, until, nearest): what changed on a Notion page "
    "since a cutoff — the changed blocks, the heading each sits under, and the counts. "
    "Reads the local capture history only, so it needs no Notion credential. It FAILS "
    "when no capture predates `since`; that is a missing baseline, never an unchanged "
    "page.\n"
    "- notion_page_snapshot(page, recurse, overlay): capture the page NOW into that "
    "history. Take one before relying on a page last read in an earlier session — the "
    "diff can only measure against captures that already exist.\n"
    "- slack_read_link(permalink, limit): read the Slack message, thread or channel a link names with YOUR OWN Slack "
    "token, connected on your dashboard secrets page; with none, or without access, it fails naming what it tried, "
    "what Slack answered and the one link that fixes it, never an empty read.\n"
    "- notion_query_mine(source, data_source, limit): the rows of a Notion table read with YOUR OWN Notion integration "
    "token, plugged on your dashboard secrets page, so it sees the tables shared with your integration; with none "
    "plugged, or a table not shared with it, it fails naming what it tried and what Notion said, never as no rows.\n"
    "- owner_ask_status(include_captures=False): read request status and optionally look up your transcript captures.\n"
    "- owner_ask_show(ask_id): read every version, message and event of an ask.\n"
    "- owner_ask_file(summary, request_id, message_id): file work you selected as a paraphrase under a new "
    "request_id (a UUID kept for the item; the same pair replays the receipt), or a stored message by message_id.\n"
    "- asks_raise_obligation(deferral): raise a deferral (what, why, due, condition, condition_args, role, ticket) on "
    "the work ledger instead of writing it in prose or a to-do list: it is read on its due day (YYYY-MM-DD), closes "
    "when its registered check passes and otherwise gets one worker. An unregistered condition is refused.\n"
    f"{outlook_tools.INSTRUCTIONS}\n"
    f"{secret_tools.INSTRUCTIONS}"
)


async def notion_page_diff(page: str, *, since: str, until: str = "", nearest: bool = False) -> DiffRunPayload:
    """What changed on a captured Notion page since a cutoff, block by block.

    ``page`` is a page id or a notion.so URL. ``since`` takes an ISO stamp, an age
    (``90m``, ``36h``, ``2d``, ``3w``) or a past weekday (``tuesday 12:00``);
    ``until`` bounds the newer end and defaults to the newest capture. Each change
    carries its kind, the section and heading it sits under, and both sides of the
    text, alongside the added/changed/removed counts. Ages count elapsed time.
    Supply an explicit UTC offset for skipped or repeated local times.

    Errors rather than answering when no capture predates ``since`` — the report
    names the oldest capture held, and ``nearest=true`` re-runs the diff from that
    capture with ``effective_since`` stating the real cutoff. Errors likewise when
    the page has never been captured, or when the window spans two renderers whose
    output is not comparable. It never returns an empty diff for any of those:
    "nothing changed" and "I cannot see that far back" are different answers.
    """

    def diff() -> DiffRunPayload:
        window = resolve_window(since, until, nearest=nearest)
        return build_diff_run(default_store(), normalize_object_id(page), window).as_dict()

    try:
        return await sync_to_async(diff, thread_sensitive=True)()
    except _REFUSALS as exc:
        raise ToolError(str(exc)) from exc


async def notion_page_snapshot(page: str, *, recurse: bool = False, overlay: str = "") -> CaptureRunPayload:
    """Capture a Notion page into the local history, and report what that recorded.

    Notion exposes no page version history, so a diff can only measure against
    captures taken beforehand — take one at the start of any work that reads a
    page, and again before trusting a page last read in an earlier session. Set
    ``recurse=true`` to capture every sub-page too; each is captured in its own
    right, and any that could not be read comes back under ``skipped`` rather than
    being dropped. Re-capturing an unchanged page is cheap: it records that the
    page was looked at again without storing a second copy or inventing a change
    point (``body_was_new`` says which happened).

    The Notion integration token resolves from ``NOTION_TOKEN``, then the ``pass``
    entry ``notion_token_pass_key`` routes on this venue; ``overlay`` picks whose
    routing to use. With neither the tool fails naming the setup, including the one
    step no code can take — sharing the integration onto the page itself.
    """

    def snapshot() -> CaptureRunPayload:
        page_id = normalize_object_id(page)
        client = build_notion_client(overlay or None)
        run = capture_tree(
            PageCapture(client), default_store(), page_id, recurse=recurse, captured_at=datetime.now(UTC)
        )
        return run.as_dict()

    try:
        return await sync_to_async(snapshot, thread_sensitive=True)()
    except _REFUSALS as exc:
        raise ToolError(str(exc)) from exc


async def slack_read_link(permalink: str, *, limit: int = 20) -> list[RawAPIDict]:
    """Read the Slack message, thread or channel *permalink* names, as the person who is asking and nobody else.

    The read uses that person's own connected Slack user token; the token of no other person and the bot's are never
    tried. A person with none connected, or a conversation they cannot see, comes back as an error that names the
    link, whose token was tried, Slack's exact answer and the link to fix it; it is never an empty list.
    """
    try:
        return await sync_to_async(personal_slack.read_link, thread_sensitive=True)(
            current_caller().key, permalink, limit=limit
        )
    except personal_slack.PersonalSlackRefusalError as exc:
        raise ToolError(str(exc)) from exc


async def notion_query_mine(source: str, *, data_source: bool = False, limit: int = 0) -> RawAPIDict:
    """Every row of a Notion database or data source, read as the person who is asking and nobody else.

    ``source`` is a database id or URL, or a data source as ``collection://<id>``. The read uses that person's own
    plugged Notion integration token; the factory's integration and every other person's are never tried. A person
    with none plugged, or a table not shared with their integration, comes back as an error that names the table,
    whose token was tried, Notion's answer and the page that fixes it; it is never an empty list.
    """
    try:
        return await sync_to_async(personal_notion.read_rows, thread_sensitive=True)(
            current_caller().key, source, data_source=data_source, limit=limit
        )
    except personal_notion.PersonalNotionRefusalError as exc:
        raise ToolError(str(exc)) from exc


def _owner_ask_status(*, include_captures: bool) -> StatusDocument:
    return build(timezone.now(), captures_for=_requester() if include_captures else None).document


async def owner_ask_status(*, include_captures: bool = False) -> StatusDocument:
    """Read request status. Set include_captures to look up your own unfiled transcript messages."""
    try:
        return await sync_to_async(_owner_ask_status, thread_sensitive=True)(include_captures=include_captures)
    except _ASK_REFUSALS as exc:
        raise ToolError(str(exc)) from exc


async def owner_ask_show(ask_id: int) -> AskDetail:
    try:
        return await sync_to_async(detail, thread_sensitive=True)(ask_id)
    except _ASK_REFUSALS as exc:
        raise ToolError(str(exc)) from exc


def _requester() -> Operator:
    if not asked_by_signed_in_person():
        message = "an owner message needs a signed-in requester"
        raise OwnerAskError(message)
    operator = operator_of(current_caller().key)
    if operator is None or not Operator.objects.admins().filter(pk=operator.pk).exists():
        message = "the signed-in requester must be a registered active admin"
        raise OwnerAskError(message)
    return operator


async def owner_ask_file(summary: str, request_id: str | None = None, message_id: int | None = None) -> FileReceipt:
    """File work the signed-in requester selected, as a paraphrase under a new request_id (a UUID kept for the item).

    The same request_id and summary replay the receipt; message_id files a stored message instead. A question ID
    means confirmation is pending.
    """
    try:
        requester = await sync_to_async(_requester, thread_sensitive=True)()
        return await sync_to_async(file_selected, thread_sensitive=True)(
            requester, summary, message_id=message_id, request_id=request_id
        )
    except _ASK_REFUSALS as exc:
        raise ToolError(str(exc)) from exc


def _raise_obligation(request: SessionDeferral) -> dict[str, int | str]:
    ask = raise_session_deferral(request)
    return {"ask_id": ask.pk, "ref": f"ask:{ask.pk}", "key": ask.origin_key}


async def asks_raise_obligation(deferral: SessionDeferral) -> dict[str, int | str]:
    """Raise a deferral on the work ledger: a promise, a follow-up or a watch that must not be forgotten.

    ``due`` is the day it is first read (YYYY-MM-DD) and ``condition`` names a registered check that closes it when
    it passes (``condition_args`` are its arguments); one of the two is required. ``role`` is the lowercase slug of
    who works it (default ``coordinator``) and ``ticket`` the pk of the ticket that hosts it. Raising the same
    ``what`` again files nothing. Write ``what`` and ``why`` in your own words.
    """
    try:
        return await sync_to_async(_raise_obligation, thread_sensitive=True)(deferral)
    except _ASK_REFUSALS as exc:
        raise ToolError(str(exc)) from exc


GROUP = McpToolGroup(
    tools=(
        McpTool("owner_ask_status", owner_ask_status, _READ_ONLY, access=_ADMIN_OR_RUN),
        McpTool("owner_ask_show", owner_ask_show, _READ_ONLY, access=_ADMIN_OR_RUN),
        McpTool("owner_ask_file", owner_ask_file, _WRITE, seam="owner_asks.filing.file_request", access=_ADMIN),
        McpTool(
            "asks_raise_obligation",
            asks_raise_obligation,
            _WRITE,
            seam=_OBLIGATION_SEAM,
            access=_ADMIN_OR_RUN,
        ),
        McpTool("notion_page_diff", notion_page_diff, _READ_ONLY, access=_ADMIN_OR_RUN),
        McpTool("slack_read_link", slack_read_link, _READ_ONLY, access=_OWN_ACCOUNT),
        McpTool("notion_query_mine", notion_query_mine, _READ_ONLY, access=_OWN_ACCOUNT),
        McpTool("notion_page_snapshot", notion_page_snapshot, _WRITE, seam=_CAPTURE_SEAM, access=_ADMIN_OR_RUN),
        *outlook_tools.TOOLS,
        *secret_tools.TOOLS,
    ),
    instructions=INSTRUCTIONS,
    requires=frozenset({Service.NOTION, Service.SLACK}),
)
