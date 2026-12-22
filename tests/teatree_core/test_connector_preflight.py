"""Loop-start connector preflight gate (refuse-to-continue on down connector).

An overlay that hard-depends on external connectors must HARD-FAIL
(refuse to continue) when one is unreachable, rather than degrade into
silent no-ops. The gate ``raise SystemExit`` with a message naming
WHICH connector is down.
"""

from collections.abc import Callable
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.db import OperationalError, connection
from django.test import TestCase

from teatree.backends.slack import http as slack_http
from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.connector_keys import Connector
from teatree.core.connector_preflight import assert_slack_scope, run_connector_preflight
from teatree.core.connector_probes import reachability_probe
from teatree.core.models import Worktree
from teatree.core.models.known_issue import KnownIssue
from teatree.core.overlay import OverlayBase, ProvisionStep
from teatree.core.overlays.connectors import ConnectorHooks, ConnectorProbe


def _fake_auth_test_post(header_value: str | None):
    """Return an ``httpx.post`` stub whose ``auth.test`` carries *header_value*.

    The granted scopes are supplied ONLY through the ``X-OAuth-Scopes``
    response header — never a fabricated JSON ``scopes`` field — so the guard
    is exercised against the same surface Slack actually uses in production.
    A ``None`` header value models a response with no scope header at all.
    """
    headers = {} if header_value is None else {"X-OAuth-Scopes": header_value}

    def fake_post(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(
            200,
            headers=headers,
            json={"ok": True, "user_id": "UBOT", "bot_id": "BBOT"},
            request=httpx.Request("POST", url),
        )

    return fake_post


class TestAssertSlackScope(TestCase):
    def test_passes_when_scope_present_in_header(self) -> None:
        with patch.object(slack_http.httpx, "post", _fake_auth_test_post("chat:write,reactions:write,users:read")):
            assert_slack_scope(SlackBotBackend(bot_token="xoxb-test"), "reactions:write")

    def test_fires_when_scope_missing_from_header(self) -> None:
        with (
            patch.object(slack_http.httpx, "post", _fake_auth_test_post("chat:write,users:read")),
            pytest.raises(RuntimeError) as excinfo,
        ):
            assert_slack_scope(SlackBotBackend(bot_token="xoxb-test"), "reactions:write")
        assert "reactions:write" in str(excinfo.value)

    def test_fires_when_header_absent_entirely(self) -> None:
        with (
            patch.object(slack_http.httpx, "post", _fake_auth_test_post(None)),
            pytest.raises(RuntimeError),
        ):
            assert_slack_scope(SlackBotBackend(bot_token="xoxb-test"), "reactions:write")


class _NoOpOverlay(OverlayBase):
    def get_repos(self) -> list[str]:
        return ["backend"]

    def get_provision_steps(self, worktree: Worktree) -> list[ProvisionStep]:
        _ = worktree
        return []


class _SlackDownOverlayConnectors(ConnectorHooks):
    def connector_preflight(self) -> list[ConnectorProbe]:
        def _probe() -> None:
            msg = "Slack auth.test failed: missing_scope"
            raise RuntimeError(msg)

        return [ConnectorProbe(Connector.MESSENGER, _probe)]


class _SlackUpOverlay(_NoOpOverlay):
    def connector_preflight(self) -> list[ConnectorProbe]:
        return [ConnectorProbe(Connector.MESSENGER, lambda: None)]


class _SlackDownOverlay(_SlackDownOverlayConnectors, OverlayBase):
    def get_repos(self) -> list[str]:
        return ["backend"]

    def get_provision_steps(self, worktree: Worktree) -> list[ProvisionStep]:
        _ = worktree
        return []


class TestOverlayBaseConnectorPreflightDefault(TestCase):
    def test_default_is_empty(self) -> None:
        # An overlay that declares nothing keeps its previous no-probe behaviour.
        assert _NoOpOverlay().connector_preflight() == []


class TestRunConnectorPreflight(TestCase):
    def test_clean_overlays_return_none(self) -> None:
        with patch(
            "teatree.core.connector_preflight.get_all_overlays",
            return_value={"clean": _NoOpOverlay()},
        ):
            assert run_connector_preflight() is None

    def test_down_connector_raises_systemexit_naming_the_connector(self) -> None:
        with (
            patch(
                "teatree.core.connector_preflight.get_all_overlays",
                return_value={"acme": _SlackDownOverlay()},
            ),
            pytest.raises(SystemExit) as excinfo,
        ):
            run_connector_preflight()

        assert excinfo.value.code != 0
        message = str(excinfo.value)
        assert "acme" in message
        assert "Slack" in message
        assert "missing_scope" in message

    def test_named_overlay_filter_skips_other_overlays(self) -> None:
        with patch(
            "teatree.core.connector_preflight.get_all_overlays",
            return_value={"clean": _NoOpOverlay(), "acme": _SlackDownOverlay()},
        ):
            # Restricting to the clean overlay must not trip the down one.
            assert run_connector_preflight("clean") is None

    def test_named_overlay_filter_still_gates_the_selected_overlay(self) -> None:
        with (
            patch(
                "teatree.core.connector_preflight.get_all_overlays",
                return_value={"clean": _NoOpOverlay(), "acme": _SlackDownOverlay()},
            ),
            pytest.raises(SystemExit) as excinfo,
        ):
            run_connector_preflight("acme")

        assert excinfo.value.code != 0

    def test_unknown_named_overlay_is_a_clean_noop(self) -> None:
        with patch(
            "teatree.core.connector_preflight.get_all_overlays",
            return_value={"acme": _SlackDownOverlay()},
        ):
            assert run_connector_preflight("does-not-exist") is None


class TestADownConnectorIsToldAndClosed(TestCase):
    def setUp(self) -> None:
        self.backend = MagicMock()
        self.backend.open_dm.return_value = "D0ADMIN"
        self.backend.post_message.return_value = {"ok": True, "ts": "1800000000.000009"}
        self.backend.get_permalink.return_value = "https://acme.slack.com/archives/D0ADMIN/p1800000000000009"
        self.enterContext(patch("teatree.core.factory.access_failure.resolve_user_id", return_value="U0APPROVER"))
        self.enterContext(patch("teatree.core.notify.resolve_user_id", return_value="U0APPROVER"))
        self.enterContext(patch("teatree.core.notify.resolve_owner_dm_backend", return_value=(self.backend, None)))
        self.enterContext(patch("teatree.core.send_proxy._safe_allowlist_check", return_value=True))

    def _run(self, overlay: OverlayBase, *, down: bool) -> None:
        with patch("teatree.core.connector_preflight.get_all_overlays", return_value={"acme": overlay}):
            if down:
                with pytest.raises(SystemExit):
                    run_connector_preflight()
            else:
                run_connector_preflight()

    def test_a_down_connector_is_told_once_to_the_approver_and_kept_open_until_it_works_again(self) -> None:
        self._run(_SlackDownOverlay(), down=True)
        self._run(_SlackDownOverlay(), down=True)

        [call] = self.backend.post_message.call_args_list
        assert call.kwargs["text"].count("<@") == 1
        assert (
            "messenger connector of the acme overlay refused (Slack auth.test failed: missing_scope)"
            in call.kwargs["text"]
        )
        assert KnownIssue.objects.open().filter(kind="access_refused").count() == 1

        self._run(_SlackUpOverlay(), down=False)

        assert not KnownIssue.objects.open().filter(kind="access_refused").exists()

    def test_an_inconclusive_probe_keeps_an_open_incident_in_either_position(self) -> None:
        self._run(_SlackDownOverlay(), down=True)
        overlay = _SlackUpOverlay()
        successful = overlay.connector_preflight()[0]
        uncertain = ConnectorProbe(Connector.MESSENGER, reachability_probe(name="service", url="https://example.test"))
        for probes in ([successful, uncertain], [uncertain, successful]):
            with (
                self.subTest(probes=probes),
                patch.object(overlay, "connector_preflight", return_value=probes),
                patch.object(httpx, "get", side_effect=httpx.ReadTimeout("no response")),
            ):
                self._run(overlay, down=False)
                assert KnownIssue.objects.open().filter(kind="access_refused").exists()
        self._run(overlay, down=False)
        assert not KnownIssue.objects.open().filter(kind="access_refused").exists()

    def test_inconclusive_evidence_and_refusal_update_one_notice(self) -> None:
        overlay = _SlackUpOverlay()
        uncertain = ConnectorProbe(Connector.MESSENGER, lambda: False)
        refused_queries: list[str] = []

        def fail_locked_query(execute: Callable[..., object], sql: str, *args: object) -> object:
            if KnownIssue._meta.db_table in sql and "FOR UPDATE" in sql:
                refused_queries.append(sql)
                message = "registry unavailable"
                raise OperationalError(message)
            return execute(sql, *args)

        with patch.object(overlay, "connector_preflight", return_value=[uncertain]):
            self._run(overlay, down=False)
            notice = KnownIssue.objects.open().get()
            assert notice.severity == KnownIssue.Severity.INFO

            self._run(_SlackDownOverlay(), down=True)
            with connection.execute_wrapper(fail_locked_query):
                self._run(overlay, down=False)
            assert len(refused_queries) == 1

        [current] = KnownIssue.objects.all()
        assert current.pk == notice.pk
        assert current.severity == KnownIssue.Severity.CRITICAL
        assert "missing_scope" in current.summary
        assert current.resolved_at is None
        self.backend.post_message.assert_called_once()

        self._run(overlay, down=False)
        assert not KnownIssue.objects.open().exists()

    def test_a_passing_first_probe_cannot_close_a_still_failing_connector(self) -> None:
        self._run(_SlackDownOverlay(), down=True)
        overlay = _SlackUpOverlay()
        seen = []

        def still_unavailable() -> None:
            seen.append(KnownIssue.objects.open().filter(kind="access_refused").exists())
            msg = "service still unavailable"
            raise RuntimeError(msg)

        probes = [*overlay.connector_preflight(), ConnectorProbe(Connector.MESSENGER, still_unavailable)]
        with patch.object(overlay, "connector_preflight", return_value=probes):
            self._run(overlay, down=True)
        assert seen == [True]
