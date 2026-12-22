"""The Socket Mode listener connects with the app token Secret Manager holds now, not the one it started with."""

from slack_sdk.errors import SlackApiError
from slack_sdk.socket_mode import SocketModeClient

from teatree.backends.slack.bot_errors import GLOBAL_TOKEN_FAILURES
from teatree.secret_store.rotated_token import replacement_for
from teatree.types import ScannerErrorClass


def connect_with_current_token(client: SocketModeClient) -> SocketModeClient:
    """Connect *client*; when Slack refuses its app token and Secret Manager has a newer one, connect a copy with it."""
    try:
        client.connect()
    except SlackApiError as refusal:
        replacement = _replacement_after(refusal, client.app_token)
        if replacement is None:
            raise
        client.close()
        current = SocketModeClient(app_token=replacement, web_client=client.web_client)
        current.socket_mode_request_listeners.extend(client.socket_mode_request_listeners)
        current.message_listeners.extend(client.message_listeners)
        current.connect()
        return current
    return client


def _replacement_after(refusal: SlackApiError, app_token: str) -> str | None:
    refused = GLOBAL_TOKEN_FAILURES.get(str(refusal.response.get("error"))) is ScannerErrorClass.AUTH
    return replacement_for(app_token) if refused else None
