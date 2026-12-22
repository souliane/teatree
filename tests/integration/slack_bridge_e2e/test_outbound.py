"""Outbound bridge: notify_user → backend → chat.postMessage."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from inline_snapshot import snapshot

from teatree.backends.slack import http as slack_http
from teatree.backends.slack.bot import SlackBotBackend
from teatree.core import backend_factory
from teatree.core import notify as core_notify
from teatree.core.backend_factory import messaging_from_overlay
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import BotPing
from teatree.core.notify import NotifyKind, notify_user
from teatree.core.overlay import OverlayConfig
from tests.integration.slack_bridge_e2e.conftest import FakeSlackTransport

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = [pytest.mark.django_db, pytest.mark.integration]


class TestOutboundBridgeEndToEnd:
    """``notify_user`` → real backend → ``chat.postMessage`` over the fake transport."""

    def test_notify_user_posts_to_chat_post_message(self, transport: FakeSlackTransport) -> None:
        """RED if ``notify_user`` stops calling ``backend.post_message``.

        Guard: removing the ``resolved_backend.post_message(...)`` call
        in ``teatree.core.notify.notify_user`` (or replacing it with a
        no-op) makes the ``chat.postMessage`` assertion fail and the
        ``BotPing`` row never reach ``SENT`` status. The body shape is
        pinned via inline-snapshot.
        """
        backend = SlackBotBackend(bot_token="xoxb-bot", user_id="U_HUMAN")

        sent = notify_user(
            "tests green",
            kind=NotifyKind.INFO,
            idempotency_key="watchdog:doctor-unreachable:sess=1;turn=1",
            audience=NotifyAudience.ADMIN_DELIVERY,
            backend=backend,
            user_id="U_HUMAN",
        )

        assert sent is True
        post_calls = transport.calls_to("chat.postMessage")
        assert len(post_calls) == 1
        call = post_calls[0]
        assert call.token == "xoxb-bot"
        assert call.payload == snapshot(
            {
                "channel": "D-USER",
                "text": ":information_source: *info*\ntests green",
            }
        )
        assert (
            BotPing.objects.get(idempotency_key="watchdog:doctor-unreachable:sess=1;turn=1").status
            == BotPing.Status.SENT
        )

    def test_per_overlay_routing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """RED if ``messaging_from_overlay`` stops honouring its ``overlay_name`` arg.

        Guard: replacing the ``_active_overlay_name(overlay_name)`` call
        in ``messaging_from_overlay`` with ``""`` or with the env var
        would route every overlay's DM through the same cached backend.
        Two distinct overlay names must yield two distinct backends
        with two distinct bot tokens — and posts must carry the right
        token (so an "alpha" overlay's DM does not land on "beta"'s
        bot). Inline-snapshot pins the (overlay → token) mapping.
        """
        per_overlay_tokens = {"alpha": "xoxb-alpha", "beta": "xoxb-beta"}
        backend_factory.reset_backend_caches()
        overlays = {
            n: SimpleNamespace(token=t, user_id=f"U_{n}", config=OverlayConfig()) for n, t in per_overlay_tokens.items()
        }

        class _Provider:
            def get_messaging(self, overlay: SimpleNamespace) -> SlackBotBackend:
                return SlackBotBackend(bot_token=overlay.token, user_id=overlay.user_id)

        # Justified scaffolding: two synthetic overlays are not expressible via a
        # single real config store, so ``get_overlay`` and the provider are patched. ``httpx``
        # stays the only real external. See the conftest module docstring.
        with (
            patch.object(backend_factory, "get_overlay", side_effect=lambda name=None: overlays[name]),
            patch.object(backend_factory, "get_backend_provider", return_value=_Provider()),
        ):
            alpha = messaging_from_overlay("alpha")
            beta = messaging_from_overlay("beta")

        assert alpha is not None
        assert beta is not None
        assert alpha is not beta

        recording = FakeSlackTransport()
        monkeypatch.setattr(slack_http.httpx, "post", recording.post)
        monkeypatch.setattr(slack_http.httpx, "get", recording.get)

        alpha.post_message(channel="D-alpha", text="for alpha only")
        beta.post_message(channel="D-beta", text="for beta only")

        observed = sorted((c.payload["channel"], c.token) for c in recording.calls_to("chat.postMessage"))
        assert observed == snapshot([("D-alpha", "xoxb-alpha"), ("D-beta", "xoxb-beta")])

    def test_idempotency_dedup_by_key(self, transport: FakeSlackTransport) -> None:
        """RED if the early-return on existing ``BotPing`` is removed.

        Guard: deleting the ``if existing is not None: return ...`` block
        in ``teatree.core.notify.notify_user`` makes the second call
        re-post to Slack instead of short-circuiting on the prior
        ``BotPing`` row.
        """
        backend = SlackBotBackend(bot_token="xoxb-bot", user_id="U_HUMAN")

        notify_user(
            "first",
            kind=NotifyKind.INFO,
            idempotency_key="watchdog:doctor-unreachable:dup-key",
            audience=NotifyAudience.ADMIN_DELIVERY,
            backend=backend,
            user_id="U_HUMAN",
        )
        first_count = len(transport.calls_to("chat.postMessage"))
        sent2 = notify_user(
            "second-skip-me",
            kind=NotifyKind.INFO,
            idempotency_key="watchdog:doctor-unreachable:dup-key",
            audience=NotifyAudience.ADMIN_DELIVERY,
            backend=backend,
            user_id="U_HUMAN",
        )

        assert sent2 is True
        assert len(transport.calls_to("chat.postMessage")) == first_count == snapshot(1)
        assert BotPing.objects.filter(idempotency_key="watchdog:doctor-unreachable:dup-key").count() == 1


class TestNotifyUserThroughOverlayFactory:
    """``notify_user(backend=None, audience=NotifyAudience.ADMIN_DELIVERY)`` resolves via ``messaging_from_overlay``.

    Closes a coverage gap left by ``test_notify.py``, which always
    passes ``backend=<MagicMock>``. This exercises the production
    fallback path that ``notify_user`` users hit when they omit
    ``backend=`` (the common case).
    """

    def test_resolves_backend_via_messaging_from_overlay(self, transport: FakeSlackTransport) -> None:
        """RED if ``notify_user`` stops falling back to ``messaging_from_overlay``.

        Guard: removing the ``backend if backend is not None else
        messaging_from_overlay()`` fallback in ``teatree.core.notify``
        makes ``notify_user(backend=None, audience=NotifyAudience.ADMIN_DELIVERY)`` always NOOP, even with a
        configured overlay.
        """
        real_backend = SlackBotBackend(bot_token="xoxb-bot", user_id="U_HUMAN")
        # Patch on the CONSUMER namespace: notify.py does
        # `from teatree.core.backend_factory import messaging_from_overlay`,
        # binding the name into teatree.core.notify. Patching the definition
        # site (backend_factory.messaging_from_overlay) would NOT intercept
        # notify_user's already-bound reference. If notify.py ever switches to
        # `import backend_factory` + `backend_factory.messaging_from_overlay(...)`,
        # move this patch target to backend_factory accordingly.
        with patch.object(core_notify, "messaging_from_overlay", return_value=real_backend):
            sent = notify_user(
                "fallback path",
                kind=NotifyKind.INFO,
                idempotency_key="watchdog:doctor-unreachable:fallback-1",
                audience=NotifyAudience.ADMIN_DELIVERY,
                backend=None,
                user_id="U_HUMAN",
            )

        assert sent is True
        post_calls = transport.calls_to("chat.postMessage")
        assert len(post_calls) == 1
        assert post_calls[0].payload["text"] == snapshot(":information_source: *info*\nfallback path")
