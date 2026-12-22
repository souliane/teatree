"""Loop-start connector preflight for the overlay.

A loop whose messenger, Notion or claude.ai connector is down does not error —
it silently no-ops (scanners find nothing, ``notify_user`` records a phantom
``SENT``, the user is told nothing). So a loop that uses a connector must instead
HARD-FAIL — refuse to continue — naming which connector is down. An instance with
no chat set up is a normal state, not a down connector: its messages live on the dashboard.

``make_connector_preflight(overlay_name)`` returns the overlay's probes for
``ConnectorHooks.connector_preflight``, each tagged with its connector, so a loop
checks only those it uses. A probe raises ``RuntimeError`` on a *definitive*
failure; ``teatree.core.connector_preflight.run_connector_preflight`` catches that
and ``raise SystemExit`` so the loop entrypoint refuses to continue.

The ``overlay_name`` is threaded into :func:`check_slack` so the Slack backend
lookup goes through ``configured_messaging_from_overlay(overlay_name=...)``. Without it, the
no-arg fallback reads ``T3_OVERLAY_NAME`` (empty in the loop tick because the
tick is overlay-agnostic and scans every overlay), ``_messaging_cache[""]`` is
``None``, and the gate hard-fails on its own mis-routing instead of a real
connector outage.

The gate fires only on a DEFINITIVE auth/scope failure, never on a transient
network blip: this preflight runs on every DUE tick, so hard-failing a
five-second WiFi drop would turn a momentary blip into an outage. Core owns both
halves of that judgement — :func:`~teatree.core.connector_probes.is_transient` is
the single transient/definitive taxonomy, and
:func:`~teatree.core.connector_probes.reachability_probe` carries the
host-reachability inversion (any HTTP status, ``401`` included, proves the host
is up; only a transport failure means down).

Only the Slack probe is overlay-specific, for its ``reactions:write`` scope
assertion: a revoked or under-scoped bot token returns ``ok:false`` — the failure
that produced a phantom ``notify_user`` success — and an ``ok:true`` response
whose scopes lack the reaction scope cannot react at all, even though
``auth.test`` itself succeeded. Notion and claude.ai need reachability only.
"""

import logging

from teatree.core.backend_factory import configured_messaging_from_overlay
from teatree.core.connector_keys import Connector, granted_scopes
from teatree.core.connector_probes import is_transient, reachability_probe
from teatree.core.overlay_loader import get_overlay
from teatree.core.overlays.connectors import ConnectorProbe

_NOTION_PROBE_URL = "https://api.notion.com/v1/users/me"
_CLAUDE_PROBE_URL = "https://claude.ai/"
_PROBE_TIMEOUT = 5.0
_REQUIRED_REACTION_SCOPE = "reactions:write"

_logger = logging.getLogger(__name__)


def check_slack(overlay_name: str) -> bool | None:
    if not get_overlay(overlay_name).config.declares_messenger:
        return None
    backend = configured_messaging_from_overlay(overlay_name=overlay_name)
    if backend is None:
        msg = f"Slack connector: the messenger {overlay_name!r} declares could not be built (no usable bot token)"
        raise RuntimeError(msg)
    try:
        response = backend.auth_test()
    except Exception as exc:
        if is_transient(exc):
            _logger.warning("Slack connector: auth.test transient failure, not hard-failing (%s)", exc)
            return False
        msg = f"Slack connector: auth.test failed definitively ({exc})"
        raise RuntimeError(msg) from exc
    if not isinstance(response, dict) or not response.get("ok"):
        error = response.get("error", "unknown") if isinstance(response, dict) else "no response"
        msg = f"Slack connector: auth.test returned not-ok ({error})"
        raise RuntimeError(msg)
    scopes = granted_scopes(response, allow_body=True)
    if not scopes:
        return False
    if _REQUIRED_REACTION_SCOPE not in scopes:
        msg = (
            f"Slack connector: reaction-path token missing {_REQUIRED_REACTION_SCOPE!r} scope "
            f"(granted: {sorted(scopes)}) — :eyes:/ack reactions would silently no-op"
        )
        raise RuntimeError(msg)
    return None


def make_connector_preflight(overlay_name: str) -> list[ConnectorProbe]:
    """The overlay's probes, each tagged with its connector, so a loop checks only the connectors it uses.

    The messenger probe is routed via ``configured_messaging_from_overlay(overlay_name=...)``; a definitively down
    connector raises ``RuntimeError`` naming it, and a transient blip is logged and tolerated.
    """
    return [
        ConnectorProbe(Connector.MESSENGER, lambda: check_slack(overlay_name)),
        ConnectorProbe(
            Connector.NOTION, reachability_probe(name="Notion", url=_NOTION_PROBE_URL, timeout=_PROBE_TIMEOUT)
        ),
        ConnectorProbe(
            Connector.MODEL, reachability_probe(name="claude.ai", url=_CLAUDE_PROBE_URL, timeout=_PROBE_TIMEOUT)
        ),
    ]


__all__ = ["check_slack", "make_connector_preflight"]
