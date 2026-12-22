from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import httpx

from teatree.core.overlay import McpToolGroup
from teatree.core.overlays.connectors import ConnectorHooks, ConnectorProbe
from teatree.forge_writes.quick_actions import neutralize_quick_actions
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.slack_links import SlackMessage

if TYPE_CHECKING:
    from slack_sdk.socket_mode import SocketModeClient

    from teatree.core.forge_pr_probe import PrProbe
    from teatree.core.models.send_audit import SendAudit
    from teatree.forge_client.forge_branch_index import BranchProbeIndex
    from teatree.forge_identity.lanes import PushLane
    from teatree.forge_writes.guard import WriteClient
    from teatree.owner_asks.owner_expedite import TicketRefs
    from teatree.types import AskerLevel

type Send = Callable[[object], httpx.Response]
type MergedField = Literal["iid", "sha", "merge_commit_sha"]


class ForgeWritesHook:
    neutralize_quick_actions = staticmethod(neutralize_quick_actions)

    @staticmethod
    def write(client: "WriteClient", method: str, endpoint: str, payload: object, send: Send) -> httpx.Response:
        from teatree.forge_writes.guard import ForgeWriteGuard

        return ForgeWriteGuard(client).write(method, endpoint, payload, send)

    @staticmethod
    def guarded_glab(
        token: str, method: str, location: str, fields: dict[str, str], run: Callable[[dict[str, str]], str]
    ) -> str:
        from teatree.forge_writes.glab import guarded_glab

        return guarded_glab(token, method, location, fields, run)

    @staticmethod
    def remember_audit(audit: "SendAudit") -> None:
        from teatree.forge_writes.audit_link import remember

        remember(audit)

    @staticmethod
    def log_receipt(key: str, text: str, artifact_url: str, message: SlackMessage | None = None) -> None:
        from teatree.forge_writes import receipts

        action = "reacted" if receipts.is_reaction(key, artifact_url) else receipts.action_of(key, artifact_url)
        receipts.log_receipt(target=key, action=action, artifact_url=artifact_url, summary=text, message=message)


def _current_index() -> "BranchProbeIndex | None":
    from teatree.forge_client import forge_branch_index

    return forge_branch_index.current()


class BranchIndexHook:
    @staticmethod
    def open_pr(repo_dir: str | Path, branch: str) -> "PrProbe | None":
        index = _current_index()
        return None if index is None else index.open_pr(repo_dir, branch)

    @staticmethod
    def warned_open_pr_failure(repo_dir: str | Path, branch: str) -> bool:
        index = _current_index()
        return index is not None and index.warned_open_pr_failure(repo_dir, branch)

    @staticmethod
    def scope() -> AbstractContextManager["BranchProbeIndex"]:
        from teatree.forge_client import forge_branch_index

        return forge_branch_index.scope()


# Every helper is imported inside its method: it loads the models, which a plain boot must not.


class OwnerIdentity:
    @staticmethod
    def delivery_id(backend: object) -> str:
        from teatree.owner_asks.question_answers import owner_slack_id

        return owner_slack_id(backend)

    @staticmethod
    def is_owner(user_id: object, owner_id: str) -> bool:
        from teatree.owner_asks.question_answers import is_owner

        return isinstance(user_id, str) and is_owner(user_id, owner_id)

    @staticmethod
    def level(user_id: object, owner_id: str) -> "AskerLevel":
        from teatree.owner_asks.question_answers import slack_asker_level

        return slack_asker_level(user_id, owner_id)

    @staticmethod
    def accepted_ids(owner_id: str) -> set[str]:
        from teatree.owner_asks.question_answers import accepted_owner_ids

        return accepted_owner_ids(owner_id)

    @staticmethod
    def log_tap(outcome: str, owner_id: str, root_ts: str, tapper_id: str, question_pk: int | None) -> None:
        from teatree.owner_asks.question_answers import TapLog, TapOutcome, is_owner

        TapLog(owner_id, root_ts, is_owner(tapper_id, owner_id)).report(TapOutcome(outcome), question_pk)


class OwnerExpedite:
    @staticmethod
    def ticket_refs(overlay_name: str) -> "TicketRefs":
        from teatree.owner_asks.owner_expedite import TicketRefs

        return TicketRefs(overlay_name)


class _DefaultConnectorHooks(ConnectorHooks):
    """External-connector concern (claude.ai / MCP)."""

    branch_index = BranchIndexHook()
    forge_writes = ForgeWritesHook()
    owner_expedite = OwnerExpedite()
    owner_identity = OwnerIdentity()

    def mcp_tool_group(self) -> McpToolGroup | None:
        """Notion capture/diff, so an agent re-reads a spec page instead of trusting a stale one."""
        from teatree.seam_default import mcp_tools

        return mcp_tools.GROUP

    def connector_preflight(self) -> list[ConnectorProbe]:
        """The messenger, Notion and claude.ai probes, each refusing only the loops that use its connector."""
        from teatree.box_probe.connector_preflight import make_connector_preflight

        return make_connector_preflight(FACTORY_OVERLAY)

    @staticmethod
    def connect_listener(client: "SocketModeClient") -> "SocketModeClient":
        from teatree.slack_bot.slack_listener import connect_with_current_token

        return connect_with_current_token(client)

    @staticmethod
    def forge_pool_client() -> httpx.Client:
        from teatree.forge_client.pool.pool import ForgePool

        return ForgePool.shared().client

    @staticmethod
    def merged_branch_field(repo: str, branch: str, field: MergedField) -> str:
        from teatree.forge_client import forge_merged_lookup

        return forge_merged_lookup.merged_branch_field(repo, branch, field)

    @staticmethod
    def push_lane(repo_path: str | Path, forge: str, remote: str, opens: str = "") -> "PushLane | None":
        from teatree.forge_identity import lanes

        return lanes.push_lane(repo_path, forge, remote, opens)

    @staticmethod
    def remote_token(remote: str, forge: str, action: str) -> str:
        from teatree.forge_identity import Action, lanes

        return lanes.direct_token(remote, forge, Action(action))

    @staticmethod
    def notion_own_token() -> str:
        from teatree.user_secrets.personal_notion import own_notion_token

        return own_notion_token()

    @staticmethod
    def mcp_caller_role(key: str) -> "AskerLevel":
        from teatree.owner_asks.question_answers import mcp_caller_level

        return mcp_caller_level(key)

    @staticmethod
    def mcp_stdio_person() -> str:
        from teatree.user_secrets.personal_access import stdio_person_key

        return stdio_person_key()

    @staticmethod
    def token_auth(token: str) -> httpx.Auth:
        from teatree.secret_store.rotated_token import RotatedTokenAuth

        return RotatedTokenAuth(token)
