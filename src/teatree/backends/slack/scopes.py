"""Slack OAuth-scope surfacing for ``auth.test``.

Slack reports the granted OAuth scopes of a token in the ``X-OAuth-Scopes``
HTTP *response header*, not in the JSON body. ``SlackBotBackend.auth_test``
surfaces the parsed set under :data:`GRANTED_SCOPES_KEY` so a scope-preflight
guard can read it without re-issuing the request. Keeping the parsing here
(separate from the backend transport) lets both the backend and the
connector-preflight guard share one source of truth.
"""

from teatree.core.connector_keys import GRANTED_SCOPES_KEY
from teatree.types import RawAPIDict

OAUTH_SCOPES_HEADER = "X-OAuth-Scopes"

# Static Slack-method → required-OAuth-scope map for the token-scope cache.
# Only the loop's write methods are listed: the
# scope a ``missing_scope`` maps to must be knowable BEFORE the call so a
# known-missing pair short-circuits pre-HTTP. Each value is the exact scope Slack
# reports in ``needed`` for that method, so the pre-call key and the observed
# failure key coincide. A method absent from this map is unguarded (its scope is
# ambiguous — e.g. ``conversations.history`` varies by channel type).
SLACK_METHOD_SCOPES: dict[str, str] = {
    "reactions.add": "reactions:write",
    "reactions.remove": "reactions:write",
    "chat.postMessage": "chat:write",
    "chat.postEphemeral": "chat:write",
}

# The user scopes a person's own connected token is asked for: reads only, a subset of the shared app's user scopes.
PERSONAL_USER_SCOPES = (
    "channels:history",
    "channels:read",
    "groups:history",
    "groups:read",
    "im:history",
    "im:read",
    "mpim:history",
    "mpim:read",
    "reactions:read",
    "search:read",
    "users:read",
)


def slack_scope_failure(body: RawAPIDict) -> str | None:
    """Return the missing scope when *body* is a Slack ``missing_scope`` error, else ``None``.

    Slack answers a scope-denied call with ``{"ok": false, "error":
    "missing_scope", "needed": "<scope>"}``. The token-scope cache's ``detect``
    hook: a non-``None`` return marks the call as a scope failure and carries the
    scope Slack named (falling back to the literal ``missing_scope`` marker when
    the ``needed`` field is absent).
    """
    if body.get("error") != "missing_scope":
        return None
    needed = body.get("needed")
    return needed if isinstance(needed, str) and needed else "missing_scope"


def parse_oauth_scopes(header: str) -> frozenset[str]:
    """Parse a comma-separated ``X-OAuth-Scopes`` header into a clean scope set."""
    return frozenset(scope.strip() for scope in header.split(",") if scope.strip())


def attach_granted_scopes(body: RawAPIDict, header_value: str) -> RawAPIDict:
    """Attach the scopes parsed from *header_value* onto *body* under :data:`GRANTED_SCOPES_KEY`.

    *body* (the ``auth.test`` JSON response) is returned mutated in place; its
    Slack-native keys (``ok`` / ``user_id`` / ``bot_id``) are left untouched.
    """
    body[GRANTED_SCOPES_KEY] = sorted(parse_oauth_scopes(header_value))
    return body


__all__ = [
    "GRANTED_SCOPES_KEY",
    "OAUTH_SCOPES_HEADER",
    "PERSONAL_USER_SCOPES",
    "SLACK_METHOD_SCOPES",
    "attach_granted_scopes",
    "parse_oauth_scopes",
    "slack_scope_failure",
]
