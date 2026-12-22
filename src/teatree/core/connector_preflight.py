"""Loop-start connector preflight gate.

A loop tick that proceeds with a down connector (Slack ``missing_scope``,
Notion unreachable) does not error — it
silently no-ops: scanners find nothing, ``notify_user`` records a phantom
``SENT``, the user is told nothing. The rule is the opposite:
*refuse to continue* when a hard-dependency connector is unreachable.

This module runs the registered overlays' :meth:`ConnectorHooks.connector_preflight`
probes for the connectors a loop uses, each probe tagged with its connector. The
first ``RuntimeError`` is fatal — ``run_connector_preflight`` ``raise SystemExit(1)``
with a message naming which connector is down, following teatree's
management-command exit convention (``raise SystemExit``, never ``typer.Exit``).
"""

from collections.abc import Collection

from teatree.core.backend_protocols import MessagingBackend
from teatree.core.connector_keys import Connector, granted_scopes
from teatree.core.factory.access_failure import announce
from teatree.core.factory.report import AccessFailure, AccessKind
from teatree.core.overlay_loader import get_all_overlays


def assert_slack_scope(backend: MessagingBackend, scope: str) -> None:
    """Raise ``RuntimeError`` when *backend*'s token lacks *scope*.

    Reads the granted OAuth scopes that ``auth.test`` surfaces from the
    ``X-OAuth-Scopes`` response header (under
    :data:`~teatree.core.connector_keys.GRANTED_SCOPES_KEY`). An overlay's
    connector-preflight callable wires this so the loop refuses to continue
    when a required scope (e.g. ``reactions:write``) is missing — rather than
    discovering ``missing_scope`` mid-tick via a phantom write success.
    """
    response = backend.auth_test()
    if not response.get("ok"):
        error = response.get("error", "unknown error")
        msg = f"Slack auth.test failed: {error}"
        raise RuntimeError(msg)
    granted = granted_scopes(response)
    if scope not in granted:
        msg = (
            f"Slack token is missing the {scope!r} scope "
            f"(granted: {', '.join(sorted(granted)) or 'none'}). "
            "Re-run `t3 setup slack-user-token` after updating the app manifest."
        )
        raise RuntimeError(msg)


def connector_finding(overlay: str, connector: Connector, reason: str = "") -> AccessFailure:
    return AccessFailure(
        kind=AccessKind.CONNECTOR,
        refused=f"The {connector} connector of the {overlay} overlay refused ({reason})",
        effect=f"the loops of that overlay that use the {connector} refuse to run while it is down or not set up",
        fix="renew the token, grant the missing scope or restore the connection; the next tick closes this",
        subject=f"connector:{overlay}:{connector}",
    )


def run_connector_preflight(overlay_name: str = "", needs: Collection[Connector] | None = None) -> None:
    """Probe the connectors in *needs* (every one when ``None``) for every registered overlay, or the one named.

    A probe that raises ``RuntimeError`` means a connector the caller uses is down or not set up; this function
    then ``raise SystemExit`` so the loop refuses to continue rather than degrade into silent no-ops.
    """
    overlays = get_all_overlays()
    if overlay_name:
        selected = {overlay_name: overlays[overlay_name]} if overlay_name in overlays else {}
    else:
        selected = overlays

    for name, overlay in selected.items():
        probes = overlay.connector_preflight()
        last_check = {probe.connector: index for index, probe in enumerate(probes)}
        inconclusive: set[Connector] = set()
        for index, probe in enumerate(probes):
            if needs is not None and probe.connector not in needs:
                continue
            try:
                if probe.check() is False:
                    inconclusive.add(probe.connector)
            except RuntimeError as exc:
                failure = connector_finding(name, probe.connector, str(exc))
                announce(failure)
                msg = (
                    f"Connector preflight failed for overlay {name!r}: {exc}. "
                    "Refusing to continue — fix the connector and retry."
                )
                # ``SystemExit`` with a str arg: Python prints it to
                # stderr and exits 1. ``.code`` is the message (truthy →
                # non-zero exit). Follows teatree's mgmt-command exit
                # convention (raise SystemExit, never typer.Exit).
                raise SystemExit(msg) from exc
            if last_check[probe.connector] == index:
                _finish_probe(connector_finding(name, probe.connector), inconclusive=probe.connector in inconclusive)


def _finish_probe(failure: AccessFailure, *, inconclusive: bool) -> None:
    if inconclusive:
        failure.note_inconclusive()
    else:
        failure.resolve()


__all__ = ["assert_slack_scope", "connector_finding", "run_connector_preflight"]
