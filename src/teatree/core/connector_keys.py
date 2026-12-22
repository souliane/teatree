"""Cross-layer connector keys owned by the domain.

``GRANTED_SCOPES_KEY`` is the dict key under which a Slack ``auth.test``
response carries its parsed granted OAuth scopes. Both the backend transport
(``backends.slack.scopes``, which writes it) and the domain preflight guard
(``core.connector_preflight``, which reads it) need the same key. It lives in
``core`` so the guard never imports ``backends``; ``slack_scopes``
re-imports it as the allowed ``backends → core`` direction.
"""

from enum import StrEnum

from teatree.types import RawAPIDict

GRANTED_SCOPES_KEY = "_granted_scopes"


class Connector(StrEnum):
    """A service a loop's jobs reach. Each is optional: a loop needs only those its jobs use."""

    MESSENGER = "messenger"
    FORGE = "forge"
    NOTION = "notion"
    MODEL = "model"


def granted_scopes(response: RawAPIDict, *, allow_body: bool = False) -> set[str]:
    """Read the scopes reported by the transport. Diagnostic probes also accept legacy body fields."""
    reported = response.get(GRANTED_SCOPES_KEY)
    header = {scope for scope in reported if isinstance(scope, str)} if isinstance(reported, list) else set()
    if header or not allow_body:
        return header
    raw = response.get("scopes")
    if raw is None:
        metadata = response.get("response_metadata")
        raw = metadata.get("scopes") if isinstance(metadata, dict) else None
    if isinstance(raw, str):
        raw = raw.split(",")
    return {s.strip() for s in raw if isinstance(s, str) and s.strip()} if isinstance(raw, list) else set()
