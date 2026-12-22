"""Shared infra for the Slack messaging-bridge integration fortress.

This package exercises the inbound bridge (Slack DM →
``PendingChatInjection`` row for the Slack answer loop) AND the outbound bridge (``notify_user`` →
backend ``post_message`` → Slack ``chat.postMessage``) end-to-end with a
fake Slack transport bolted onto the ``httpx`` boundary so the only
thing mocked is the network. Every other layer — the real
``SlackBotBackend``, the real ``teatree.slack_catchup`` replay, real
``PendingChatInjection`` rows in the Django DB, the real hook router,
the real ``notify_user``, the real ``loops_tick`` management command —
runs unmodified. The split into ``test_inbound`` / ``test_outbound`` /
``test_routing`` / ``test_backend_error_paths`` mirrors the
``tests/teatree_core/management_commands/`` package convention.

The marker ``@pytest.mark.integration`` puts each test class on the
integration-tests selector so CI runs the fortress on every PR.

Anti-vacuous evidence: each test names the production line whose
removal would turn it RED. The PR body records that line-to-test
mapping plus the actual RED runs that confirm the guard.

Justified scaffolding: the per-overlay routing tests
deliberately patch ``backend_factory.get_overlay`` and the backend
provider rather than only ``httpx``. Exercising per-overlay token isolation
needs multiple synthetic overlay configs that are not expressible via
a single real config store, so the config-resolution seam is
patched to inject them. ``httpx`` (the network) and
``teatree.utils.secrets.read_pass`` (the password store) remain the
only true externals and stay real. This deviation from the epic's
literal "mock only httpx" guidance is intentional — do not "fix" it
back to a single real TOML; that would risk coverage drift on the
per-overlay routing branches.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from teatree.backends.slack import http as slack_http
from teatree.backends.slack.bot import SlackBotBackend
from teatree.config.settings import TeaTreeConfig, UserSettings
from teatree.loops.slack_catchup_job import CatchUpState
from tests._loop_registry import write_loop_registry
from tests._pydantic_mcp_stub import a_pydantic_run_serves_no_in_process_mcp

__all__ = ["a_pydantic_run_serves_no_in_process_mcp"]


@pytest.fixture(autouse=True)
def _isolate_catch_up_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(CatchUpState, "path", staticmethod(lambda overlay: tmp_path / f"state-{overlay}.json"))


# ── Fake Slack transport ──────────────────────────────────────────────


@dataclass
class _Call:
    method: str
    url: str
    token: str
    payload: dict[str, Any]


@dataclass
class FakeSlackTransport:
    """Recording fake Slack transport at the ``httpx`` boundary.

    Routes every ``slack.com/api/<method>`` request to a scripted
    response keyed by the URL's last segment. POST bodies arrive as
    ``json=``; GET bodies arrive as ``params=``. Each call is appended
    to :attr:`calls` so tests can assert who-called-what-with.
    Per-method handlers can be overridden by setting ``handlers[name]``.
    """

    calls: list[_Call] = field(default_factory=list)
    handlers: dict[str, Callable[[dict[str, Any], dict[str, str]], dict[str, Any]]] = field(default_factory=dict)
    default_responses: dict[str, dict[str, Any]] = field(
        default_factory=lambda: {
            "auth.test": {"ok": True, "user_id": "B_BOT"},
            "conversations.open": {"ok": True, "channel": {"id": "D-USER"}},
            "conversations.history": {"ok": True, "messages": []},
            "conversations.replies": {"ok": True, "messages": []},
            "chat.postMessage": {"ok": True, "ts": "1700000000.000100", "channel": "D-USER"},
            "chat.getPermalink": {
                "ok": True,
                "permalink": "https://example.slack.com/archives/D-USER/p1700000000000100",
            },
            "reactions.add": {"ok": True},
            "reactions.get": {"ok": True, "message": {"reactions": []}},
            "conversations.info": {"ok": True, "channel": {"is_ext_shared": False}},
            "users.lookupByEmail": {"ok": False, "error": "users_not_found"},
            "users.list": {"ok": True, "members": []},
        }
    )

    def _method_name(self, url: str) -> str:
        return url.rsplit("/", maxsplit=1)[-1]

    def _respond(
        self,
        *,
        http_method: str,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> httpx.Response:
        method = self._method_name(url)
        token = headers.get("Authorization", "").removeprefix("Bearer ")
        self.calls.append(_Call(method=method, url=url, token=token, payload=dict(payload)))
        handler = self.handlers.get(method)
        if handler:
            body: dict[str, Any] = handler(payload, headers)
        else:
            body = self.default_responses.get(method, {"ok": True})
        request = httpx.Request(http_method, url)
        return httpx.Response(200, json=body, request=request)

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return self._respond(
            http_method="POST",
            url=url,
            headers=dict(kwargs.get("headers", {})),
            payload=dict(kwargs.get("json", {})),
        )

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return self._respond(
            http_method="GET",
            url=url,
            headers=dict(kwargs.get("headers", {})),
            payload=dict(kwargs.get("params", {})),
        )

    def calls_to(self, method: str) -> list[_Call]:
        return [c for c in self.calls if c.method == method]


def _within(ts: str, params: dict[str, Any]) -> bool:
    inclusive = str(params.get("inclusive", "")).lower() in {"true", "1"}
    value = float(ts)
    oldest = float(params.get("oldest") or 0)
    latest = float(params.get("latest") or "inf")
    after = value >= oldest if inclusive else value > oldest
    before = value <= latest if inclusive else value < latest
    return after and before


def _page(items: list[dict[str, Any]], params: dict[str, Any]) -> dict[str, Any]:
    start = int(params.get("cursor") or 0)
    end = start + int(params.get("limit") or 100)
    body: dict[str, Any] = {"ok": True, "messages": items[start:end], "has_more": end < len(items)}
    if end < len(items):
        body["response_metadata"] = {"next_cursor": str(end)}
    return body


def _as_root(message: dict[str, Any], thread: list[dict[str, Any]]) -> dict[str, Any]:
    if not thread:
        return message
    latest = max((r["ts"] for r in thread), key=float)
    return {**message, "thread_ts": message["ts"], "reply_count": len(thread), "latest_reply": latest}


def serve_history(
    transport: FakeSlackTransport,
    messages: list[dict[str, Any]],
    replies: dict[str, list[dict[str, Any]]] | None = None,
    *,
    refused: dict[str, str] | None = None,
) -> None:
    """Serve ``conversations.history`` / ``conversations.replies`` the way Slack pages them.

    Honours ``oldest`` / ``latest`` / ``inclusive`` / ``limit`` / ``cursor``; history pages
    newest first, replies oldest first with the root always leading. A root listed in
    *replies* gets ``thread_ts``, ``reply_count`` and ``latest_reply`` stamped on it; one
    absent from *messages* is a followed thread whose root history never lists. A root
    keyed in *refused* answers ``conversations.replies`` with that Slack error code.
    """
    threads = replies or {}
    refusals = refused or {}
    roots = {msg["ts"]: _as_root(msg, threads.get(msg["ts"], [])) for msg in messages}
    followed = {ts: _as_root({"ts": ts}, reply_list) for ts, reply_list in threads.items() if ts not in roots}

    def history(params: dict[str, Any], _headers: dict[str, str]) -> dict[str, Any]:
        selected = [m for m in roots.values() if _within(m["ts"], params)]
        return _page(sorted(selected, key=lambda m: float(m["ts"]), reverse=True), params)

    def thread(params: dict[str, Any], _headers: dict[str, str]) -> dict[str, Any]:
        ts = str(params.get("ts"))
        if ts in refusals:
            return {"ok": False, "error": refusals[ts]}
        root = roots.get(ts) or followed.get(ts)
        if root is None:
            return {"ok": False, "error": "thread_not_found"}
        later = [{**r, "thread_ts": root["ts"]} for r in threads.get(root["ts"], []) if _within(r["ts"], params)]
        return _page([root, *sorted(later, key=lambda m: float(m["ts"]))], params)

    transport.handlers["conversations.history"] = history
    transport.handlers["conversations.replies"] = thread


@pytest.fixture(autouse=True)
def _isolate_bundled_overlay_module() -> Iterator[None]:
    """Drop the ``tests._core_test_overlay`` module + cache after each test.

    The fortress tests reach :func:`teatree.core.notify.notify_user`
    (directly or via the management-command tick), whose ``maybe_linkify``
    path calls ``overlay_loader.get_overlay`` → ``_discover_overlays``.
    The first call imports ``tests._core_test_overlay``, whose
    ``TeatreeOverlay`` class evaluates
    ``OverlayConfig(overlay_name="t3-teatree")`` at class-definition time
    against the live ``teatree.config.load_config()``. The resulting
    ``TeatreeOverlay.config`` is a class-level singleton bound to that
    first-import config, so downstream tests that
    ``patch("teatree.config.load_config")`` and expect a fresh class build
    (notably ``test_reads_t3_teatree_table_not_bare_teatree`` for
    ) silently see the stale class attribute and
    fail. ``overlay_loader.reset_overlay_cache()`` alone is insufficient —
    it clears the ``lru_cache`` but leaves the imported module (and its
    class attribute) in ``sys.modules``.

    Removing the module here lets the next first-import (typically inside
    the victim's ``with patch(...)`` context) re-evaluate the class body
    under the test's patched ``load_config``. Pairing with
    ``reset_overlay_cache`` keeps the ``_discover_overlays`` cache aligned
    so the rebuild actually fires.
    """
    import sys

    from teatree.core import overlay_loader

    try:
        yield
    finally:
        overlay_loader.reset_overlay_cache()
        sys.modules.pop("tests._core_test_overlay", None)


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> FakeSlackTransport:
    """Install :class:`FakeSlackTransport` as the ``httpx`` boundary for slack_bot."""
    fake = FakeSlackTransport()
    monkeypatch.setattr(slack_http.httpx, "post", fake.post)
    monkeypatch.setattr(slack_http.httpx, "get", fake.get)
    return fake


@pytest.fixture
def overlay_backend(transport: FakeSlackTransport) -> Iterator[SlackBotBackend]:
    """A real bot backend over the fake transport, resolved by the catch-up and the recorder alike."""
    backend = SlackBotBackend(bot_token="xoxb-bot", user_id="U_HUMAN")
    with (
        patch("teatree.loops.slack_catchup_job.messaging_from_overlay", return_value=backend),
        patch("teatree.loops.slack_inbound.messaging_from_overlay", return_value=backend),
    ):
        yield backend


# ── Test-side config ──────────────────────────────────────────────────


def fake_config(raw: dict[str, Any]) -> TeaTreeConfig:
    """A REAL ``TeaTreeConfig`` carrying synthetic ``[overlays.*]`` tables.

    The synthetic part is only ``raw`` — the per-overlay registry the routing tests
    inject, which a single real config store cannot express. ``user`` is the genuine
    ``UserSettings``, not a mirror of it.

    A hand-written mirror dataclass used to stand here and it drifted twice (``dogfood_smoke_skill``):
    ``get_effective_settings``
    rebuilds settings with ``replace(base, **layered)`` where ``layered`` carries every
    key in ``PROMOTED_OVERLAY_CODE_DEFAULT_KEYS``, and ``replace`` re-invokes
    ``base.__class__(**changes)``, so any promoted key the mirror had not been updated
    with raised ``TypeError``. Using the real class makes that whole drift class
    unrepresentable rather than merely guarded — there is no second field list to keep
    in sync, so nothing to fall behind.
    """
    return TeaTreeConfig(raw=raw, user=UserSettings())


# ── Helpers ───────────────────────────────────────────────────────────


def _own_loop(session_id: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Register ``session_id`` as the loop owner via the hook router's registry."""
    import os
    import time

    from hooks.scripts import loop_registry_path, state_files

    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(state_files, "STATE_DIR", state)
    registry_dir = tmp_path / "loop_registry"
    registry_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("T3_LOOP_REGISTRY_DIR", str(registry_dir))
    write_loop_registry(
        {
            loop_registry_path.OWNER_LOOP: {
                "session_id": session_id,
                "agent_id": "test",
                "pid": os.getpid(),
                "heartbeat_ts": int(time.time()),
            }
        }
    )
