"""Tests for ``teatree.box_probe.connector_preflight`` — the loop-start gate.

Guards the directive: the overlay cannot work without claude.ai, Notion,
and Slack connectors — it must HARD-FAIL (refuse to continue) when any is
unreachable rather than tick into silent no-ops. Only the unstoppable
externals are mocked (the Slack messaging backend and the httpx
boundary); ``make_connector_preflight`` and ``DefaultOverlay`` are real.
"""

from collections.abc import Iterator
from unittest.mock import MagicMock, PropertyMock, patch

import httpx
import pytest

from teatree.backends.slack.scopes import attach_granted_scopes
from teatree.box_probe import connector_preflight
from teatree.core.connector_keys import Connector
from teatree.core.overlay import OverlayConfig
from teatree.seam_default.overlay import DefaultOverlay


def _ok_slack() -> MagicMock:
    backend = MagicMock()
    backend.auth_test.return_value = {"ok": True, "user_id": "UBOT"}
    return backend


def _slack_down() -> MagicMock:
    backend = MagicMock()
    backend.auth_test.return_value = {"ok": False, "error": "invalid_auth"}
    return backend


def _run_every_probe(overlay_name: str) -> None:
    for probe in connector_preflight.make_connector_preflight(overlay_name):
        probe.check()


@pytest.fixture
def _a_messenger_is_declared() -> Iterator[None]:
    with patch.object(OverlayConfig, "declares_messenger", new_callable=PropertyMock, return_value=True):
        yield


def _reachable(url: str, **_kwargs: object) -> httpx.Response:
    return httpx.Response(200, request=httpx.Request("GET", url))


#: Every ``httpx.TransportError`` subclass a real network blip surfaces as. The
#: overlay's own list named four of them, so a reset connection or a proxy hiccup
#: was classified definitive and hard-stopped the loop.
_TRANSIENT_BLIPS: list[httpx.HTTPError] = [
    httpx.ConnectTimeout("slow"),
    httpx.ConnectError("dns"),
    httpx.ReadTimeout("slow read"),
    httpx.ReadError("reset"),
    httpx.WriteError("broken pipe"),
    httpx.CloseError("closed"),
    httpx.LocalProtocolError("local"),
    httpx.RemoteProtocolError("remote"),
    httpx.ProxyError("proxy"),
]


class TestAnOverlayWithNoChat:
    def test_an_overlay_that_names_no_chat_passes_without_asking_any_chat(self) -> None:
        with (
            patch.object(OverlayConfig, "declares_messenger", new_callable=PropertyMock, return_value=False),
            patch.object(connector_preflight, "configured_messaging_from_overlay") as built,
        ):
            assert connector_preflight.check_slack("t3-teatree") is None

        built.assert_not_called()


@pytest.mark.usefixtures("_a_messenger_is_declared")
class TestSlackProbe:
    def test_a_declared_slack_that_could_not_be_built_stays_a_red_error(self) -> None:
        with (
            patch.object(connector_preflight, "configured_messaging_from_overlay", return_value=None),
            pytest.raises(RuntimeError, match=r"could not be built") as raised,
        ):
            connector_preflight.check_slack("t3-teatree")

        assert "could not be built" in str(raised.value)

    def testcheck_slack_routes_through_per_overlay_messaging(self) -> None:
        # Regression: a bare messaging lookup reads
        # ``T3_OVERLAY_NAME`` (empty in the loop tick) and returns ``None``,
        # so the gate hard-fails on its own mis-routing. The preflight must
        # name the overlay (``overlay_name="t3-teatree"``) explicitly.
        calls: list[dict[str, object]] = []

        def _spy(*_args: object, **kwargs: object) -> MagicMock:
            calls.append(dict(kwargs))
            return _ok_slack()

        with patch.object(connector_preflight, "configured_messaging_from_overlay", side_effect=_spy):
            connector_preflight.check_slack("t3-teatree")
        assert calls == [{"overlay_name": "t3-teatree"}]

    def test_auth_test_not_ok_raises_naming_slack(self) -> None:
        backend = MagicMock()
        backend.auth_test.return_value = {"ok": False, "error": "missing_scope"}
        with (
            patch.object(connector_preflight, "configured_messaging_from_overlay", return_value=backend),
            pytest.raises(RuntimeError, match=r"Slack connector.*missing_scope"),
        ):
            connector_preflight.check_slack("t3-teatree")

    def test_auth_test_invalid_auth_raises(self) -> None:
        # A revoked/invalid token is a definitive auth failure — it must hard-fail.
        backend = MagicMock()
        backend.auth_test.return_value = {"ok": False, "error": "invalid_auth"}
        with (
            patch.object(connector_preflight, "configured_messaging_from_overlay", return_value=backend),
            pytest.raises(RuntimeError, match=r"Slack connector.*invalid_auth"),
        ):
            connector_preflight.check_slack("t3-teatree")

    @pytest.mark.parametrize("exc", _TRANSIENT_BLIPS)
    def test_transient_blip_does_not_raise(self, exc: httpx.HTTPError) -> None:
        backend = MagicMock()
        backend.auth_test.side_effect = exc
        with patch.object(connector_preflight, "configured_messaging_from_overlay", return_value=backend):
            assert connector_preflight.check_slack("t3-teatree") is False

    def test_transient_5xx_status_error_does_not_raise(self) -> None:
        # A transient 503 from response.raise_for_status() inside auth.test is
        # not a credential failure — log and tolerate, never hard-fail.
        request = httpx.Request("POST", "https://slack.com/api/auth.test")
        response = httpx.Response(503, request=request)
        backend = MagicMock()
        backend.auth_test.side_effect = httpx.HTTPStatusError("503", request=request, response=response)
        with patch.object(connector_preflight, "configured_messaging_from_overlay", return_value=backend):
            assert connector_preflight.check_slack("t3-teatree") is False

    def test_definitive_4xx_status_error_raises(self) -> None:
        # A 401 is NOT transient — a definitively bad token must hard-fail.
        request = httpx.Request("POST", "https://slack.com/api/auth.test")
        response = httpx.Response(401, request=request)
        backend = MagicMock()
        backend.auth_test.side_effect = httpx.HTTPStatusError("401", request=request, response=response)
        with (
            patch.object(connector_preflight, "configured_messaging_from_overlay", return_value=backend),
            pytest.raises(RuntimeError, match=r"Slack connector.*definitively"),
        ):
            connector_preflight.check_slack("t3-teatree")

    def test_missing_reactions_write_scope_raises(self) -> None:
        # B3: auth.test succeeds but the reaction-path token lacks
        # reactions:write — the original failure class. Definitive scope
        # failure → hard-fail. Pre-fix this passed (bug); post-fix it raises.
        backend = MagicMock()
        backend.auth_test.return_value = {
            "ok": True,
            "user_id": "UBOT",
            "scopes": "chat:write,channels:read",
        }
        with (
            patch.object(connector_preflight, "configured_messaging_from_overlay", return_value=backend),
            pytest.raises(RuntimeError, match=r"reaction-path token missing 'reactions:write'"),
        ):
            connector_preflight.check_slack("t3-teatree")

    def test_missing_reactions_write_scope_in_response_metadata_raises(self) -> None:
        # Slack also surfaces granted scopes under response_metadata.scopes (list form).
        backend = MagicMock()
        backend.auth_test.return_value = {
            "ok": True,
            "user_id": "UBOT",
            "response_metadata": {"scopes": ["chat:write", "channels:read"]},
        }
        with (
            patch.object(connector_preflight, "configured_messaging_from_overlay", return_value=backend),
            pytest.raises(RuntimeError, match=r"reaction-path token missing 'reactions:write'"),
        ):
            connector_preflight.check_slack("t3-teatree")

    def test_real_transport_metadata_controls_the_probe(self) -> None:
        backend = _ok_slack()
        with patch.object(connector_preflight, "configured_messaging_from_overlay", return_value=backend):
            backend.auth_test.return_value = attach_granted_scopes({"ok": True}, "chat:write")
            with pytest.raises(RuntimeError, match="reactions:write"):
                connector_preflight.check_slack("t3-teatree")
            backend.auth_test.return_value = attach_granted_scopes({"ok": True}, "chat:write,reactions:write")
            assert connector_preflight.check_slack("t3-teatree") is None

    def test_ok_slack_with_reactions_write_scope_passes(self) -> None:
        backend = MagicMock()
        backend.auth_test.return_value = {
            "ok": True,
            "user_id": "UBOT",
            "scopes": "chat:write,reactions:write,channels:read",
        }
        with patch.object(connector_preflight, "configured_messaging_from_overlay", return_value=backend):
            assert connector_preflight.check_slack("t3-teatree") is None

    def test_ok_slack_without_reported_scopes_passes(self) -> None:
        # When Slack does not report scopes at all we cannot prove a missing
        # scope — that is not a definitive failure, so do not hard-fail.
        with patch.object(connector_preflight, "configured_messaging_from_overlay", return_value=_ok_slack()):
            assert connector_preflight.check_slack("t3-teatree") is False


@pytest.mark.usefixtures("_a_messenger_is_declared")
class TestReachabilityProbes:
    """The reachability half now runs on core's ``reachability_probe``.

    ``run_loop_connector_preflight`` fires on every DUE tick, so a five-second
    WiFi drop used to hard-stop the loop: the probe raised on any
    ``httpx.HTTPError`` and never consulted the transient taxonomy sitting in
    the same module. A transient failure proves nothing and must fail open;
    only a definitive one (a config bug like an unsupported scheme) hard-fails.
    """

    @pytest.mark.parametrize("exc", _TRANSIENT_BLIPS)
    def test_a_transient_blip_never_kills_the_tick(self, exc: httpx.HTTPError) -> None:
        with (
            patch.object(connector_preflight, "configured_messaging_from_overlay", return_value=_ok_slack()),
            patch.object(httpx, "get", side_effect=exc),
        ):
            assert _run_every_probe("t3-teatree") is None

    def test_a_definitive_transport_failure_still_hard_fails(self) -> None:
        with (
            patch.object(connector_preflight, "configured_messaging_from_overlay", return_value=_ok_slack()),
            patch.object(httpx, "get", side_effect=httpx.UnsupportedProtocol("bad scheme")),
            pytest.raises(RuntimeError, match=r"Notion"),
        ):
            _run_every_probe("t3-teatree")

    def test_any_http_status_counts_as_reachable(self) -> None:
        # A 401 from Notion still proves the host is up — not a down connector.
        def _unauthorized(url: str, **_kwargs: object) -> httpx.Response:
            return httpx.Response(401, request=httpx.Request("GET", url))

        with (
            patch.object(connector_preflight, "configured_messaging_from_overlay", return_value=_ok_slack()),
            patch.object(httpx, "get", side_effect=_unauthorized),
        ):
            assert _run_every_probe("t3-teatree") is None


@pytest.mark.usefixtures("_a_messenger_is_declared")
class TestMakeConnectorPreflight:
    def test_all_connectors_up_returns_none(self) -> None:
        with (
            patch.object(connector_preflight, "configured_messaging_from_overlay", return_value=_ok_slack()),
            patch.object(httpx, "get", side_effect=_reachable),
        ):
            assert _run_every_probe("t3-teatree") is None

    def test_make_connector_preflight_threads_overlay_name_through_slack(self) -> None:
        # Regression at the make_ layer: when wired up via
        # ``DefaultOverlay`` (overlay_name="t3-teatree"), the slack probe inside
        # the returned callable must call ``messaging_from_overlay`` with
        # ``overlay_name="t3-teatree"`` — never the bare no-arg form.
        calls: list[dict[str, object]] = []

        def _spy(*_args: object, **kwargs: object) -> MagicMock:
            calls.append(dict(kwargs))
            return _ok_slack()

        with (
            patch.object(connector_preflight, "configured_messaging_from_overlay", side_effect=_spy),
            patch.object(httpx, "get", side_effect=_reachable),
        ):
            _run_every_probe("t3-teatree")
        assert calls == [{"overlay_name": "t3-teatree"}]

    def test_slack_down_fails_first(self) -> None:
        with (
            patch.object(connector_preflight, "configured_messaging_from_overlay", return_value=_slack_down()),
            patch.object(httpx, "get", side_effect=_reachable),
            pytest.raises(RuntimeError, match="Slack connector"),
        ):
            _run_every_probe("t3-teatree")

    def test_notion_blip_is_tolerated_when_slack_up(self) -> None:
        # A connect error against Notion is a network blip, not a down connector:
        # the tick continues and the manifest gate reports the outage separately.
        with (
            patch.object(connector_preflight, "configured_messaging_from_overlay", return_value=_ok_slack()),
            patch.object(httpx, "get", side_effect=httpx.ConnectError("notion")),
        ):
            assert _run_every_probe("t3-teatree") is None


@pytest.mark.usefixtures("_a_messenger_is_declared")
class TestDefaultOverlayWiring:
    def test_each_probe_names_the_connector_it_checks(self) -> None:
        probes = DefaultOverlay().connector_preflight()
        assert [probe.connector for probe in probes] == [Connector.MESSENGER, Connector.NOTION, Connector.MODEL]

    def test_overlay_preflight_raises_when_slack_down(self) -> None:
        check = DefaultOverlay().connector_preflight()[0].check
        with (
            patch.object(connector_preflight, "configured_messaging_from_overlay", return_value=_slack_down()),
            pytest.raises(RuntimeError, match="Slack connector"),
        ):
            check()

    def test_overlay_preflight_binds_t3_teatree_overlay_name(self) -> None:
        # Regression at the integration boundary: the callable produced
        # by ``DefaultOverlay.get_connector_preflight`` must route the Slack
        # probe via ``configured_messaging_from_overlay(overlay_name="t3-teatree")``.
        # Pre-fix the messaging lookup was called no-arg →
        # ``T3_OVERLAY_NAME`` was empty in the loop tick →
        # backend was ``None`` → the gate hard-failed every tick.
        check = DefaultOverlay().connector_preflight()[0].check
        calls: list[dict[str, object]] = []

        def _spy(*_args: object, **kwargs: object) -> MagicMock:
            calls.append(dict(kwargs))
            return _ok_slack()

        with (
            patch.object(connector_preflight, "configured_messaging_from_overlay", side_effect=_spy),
            patch.object(httpx, "get", side_effect=_reachable),
        ):
            check()
        assert calls == [{"overlay_name": "t3-teatree"}]
