"""A person's own Slack reads: their own user token reads a link they hand over, and nobody else's is ever tried."""

import httpx

from teatree.backends.slack.endpoint import SLACK_API_URL, bearer_headers
from teatree.core.backend_factory import messaging_from_overlay
from teatree.core.models.loop_schedule import owner_zone
from teatree.core.slack_read import (
    ReadWindow,
    SlackReadError,
    parse_target,
    read_messages,
    read_only_getter,
    render_json,
)
from teatree.ops.models import Operator
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import RawAPIDict
from teatree.user_secrets.personal_access import connected, operator_of, setup_link
from teatree.user_secrets.slack_user_token import personal_slack_token as stored_slack_token

_TIMEOUT_SECONDS = 10.0


class PersonalSlackRefusalError(Exception):
    """A read that could not be done, said whole: what was tried, with whose token, and what Slack answered."""


def http_client() -> httpx.Client:
    return httpx.Client(timeout=_TIMEOUT_SECONDS)


def personal_slack_token(operator: Operator) -> str:
    """The operator's own connected Slack user token; empty for one who never connected it or disconnected it."""
    if not connected(operator, "slack"):
        return ""
    return stored_slack_token(operator.gitlab_handle)


def _refusal(permalink: str, *, whose: str, credential: str, error: str, fix: str) -> PersonalSlackRefusalError:
    return PersonalSlackRefusalError(
        f"Could not read {permalink}. Tried: {whose}'s own Slack user token ({credential}). "
        f"Slack answered: {error}. Fix: {fix}"
    )


def read_link(person: str, permalink: str, *, limit: int = 20) -> list[RawAPIDict]:
    """The messages *permalink* names, read with *person*'s own Slack token; a refusal names every step it took."""
    operator = operator_of(person)
    if operator is None:
        raise _refusal(
            permalink,
            whose=person or "nobody",
            credential="no personal token: the caller is not an active registered person",
            error="no_personal_credential",
            fix=f"ask an admin to register you, then connect Slack at {setup_link()}",
        )
    whose = operator.gitlab_handle
    if not (token := personal_slack_token(operator)):
        raise _refusal(
            permalink,
            whose=whose,
            credential="none connected",
            error="no_personal_credential",
            fix=f"connect your Slack account at {setup_link()}, then ask again",
        )
    try:
        target = parse_target(permalink)
    except ValueError as exc:
        raise _refusal(
            permalink, whose=whose, credential="connected", error=str(exc), fix="send a Slack message or channel link"
        ) from exc
    backend = messaging_from_overlay(FACTORY_OVERLAY)

    def with_their_token(method: str, params: dict[str, str | int]) -> RawAPIDict:
        return backend.get(method, params, token=token)  # ty: ignore[unresolved-attribute]

    try:
        rows = read_messages(read_only_getter(with_their_token), target, ReadWindow(limit=limit))
        return render_json(rows, owner_zone())
    except SlackReadError as exc:
        fix = (
            f"reconnect Slack at {setup_link()} and grant {exc.needed}"
            if exc.needed
            else f"you must be a member of that conversation (ask to be invited at {permalink})"
        )
        raise _refusal(permalink, whose=whose, credential="connected", error=exc.error, fix=fix) from exc


def revoke_at_slack(operator: Operator) -> bool:
    """Tell Slack to invalidate the operator's connected token; ``True`` when Slack confirmed it."""
    if not (token := personal_slack_token(operator)):
        return False
    try:
        with http_client() as client:
            body = client.post(f"{SLACK_API_URL}/auth.revoke", headers=bearer_headers(token)).json()
    except (httpx.HTTPError, ValueError):
        return False
    return bool(body.get("ok")) if isinstance(body, dict) else False
