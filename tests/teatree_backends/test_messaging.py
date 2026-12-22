"""Tests for MessagingBackend implementations (Noop, Slack)."""

import threading
from concurrent.futures import ThreadPoolExecutor
from typing import cast

import httpx
import pytest

from teatree.backends.messaging_noop import NoopMessagingBackend
from teatree.backends.slack import http as slack_http
from teatree.backends.slack import scopes as slack_scopes
from teatree.backends.slack.bot import SlackBotBackend
from teatree.backends.slack.bot_errors import SlackReadRefusedError
from teatree.backends.slack.token_validation import SlackTokenMissingError
from teatree.core.backend_protocols import MessagingBackend
from teatree.types import RawAPIDict


def test_noop_satisfies_messaging_protocol() -> None:
    assert isinstance(NoopMessagingBackend(), MessagingBackend)


def test_noop_returns_empty_for_inbound() -> None:
    backend = NoopMessagingBackend()
    assert backend.fetch_mentions(since="x") == []
    assert backend.fetch_reactions(since="x") == []
    assert backend.fetch_thread_replies(channel="D1", thread_ts="root.ts") == []


def test_noop_returns_empty_dict_for_outbound() -> None:
    backend = NoopMessagingBackend()
    assert backend.post_message(channel="C", text="hi") == {}
    assert backend.post_reply(channel="C", ts="123", text="hi") == {}
    assert backend.react(channel="C", ts="123", emoji="eyes") == {}
    assert backend.post_routed(channel="C", text="hi") == {}
    assert backend.react_routed(channel="C", ts="123", emoji="eyes") == {}
    assert backend.resolve_user_id("alice") == ""
    assert backend.resolve_unique_active_user_id("alice") == ""
    assert backend.resolve_usergroup_id("reviewers") == ""


def test_slack_satisfies_messaging_protocol() -> None:
    assert isinstance(SlackBotBackend(bot_token="xoxb-x"), MessagingBackend)


def test_slack_backend_resolves_unique_active_user_from_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = SlackBotBackend(bot_token="xoxb-test")
    calls: list[tuple[str, dict[str, str | int]]] = []

    def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
        calls.append((method, params))
        return {
            "ok": True,
            "members": [
                {
                    "id": "UPEER00",
                    "name": "peer",
                    "deleted": False,
                    "is_bot": False,
                    "is_restricted": False,
                    "is_ultra_restricted": False,
                },
            ],
        }

    monkeypatch.setattr(backend, "get", get)

    assert backend.resolve_unique_active_user_id("peer") == "UPEER00"
    assert calls == [("users.list", {"limit": 200})]


def test_slack_post_message_omits_thread_ts_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_post(
        url: str, *, headers: dict[str, str], json: dict[str, object], timeout: float, auth: object = None
    ) -> httpx.Response:
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        return httpx.Response(200, json={"ok": True, "ts": "1.2"}, request=httpx.Request("POST", url))

    monkeypatch.setattr(slack_http.httpx, "post", fake_post)
    backend = SlackBotBackend(bot_token="xoxb-test")

    result = backend.post_message(channel="C42", text="hello")

    assert result == {"ok": True, "ts": "1.2"}
    assert captured["url"] == "https://slack.com/api/chat.postMessage"
    payload = cast("dict[str, object]", captured["json"])
    assert payload == {"channel": "C42", "text": "hello"}


def test_slack_post_message_includes_thread_ts_when_set(monkeypatch: pytest.MonkeyPatch) -> None:
    payloads: list[dict[str, object]] = []

    def fake_post(url: str, **kwargs: object) -> httpx.Response:
        payloads.append(cast("dict[str, object]", kwargs["json"]))
        return httpx.Response(200, json={"ok": True}, request=httpx.Request("POST", url))

    monkeypatch.setattr(slack_http.httpx, "post", fake_post)
    backend = SlackBotBackend(bot_token="xoxb-test")

    backend.post_message(channel="C42", text="hello", thread_ts="123.456")

    assert payloads[0] == {"channel": "C42", "text": "hello", "thread_ts": "123.456"}


class TestSlackReact:
    @pytest.mark.django_db
    def test_slack_react_calls_reactions_add(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, object] = {}

        def fake_post(url: str, **kwargs: object) -> httpx.Response:
            captured[url.rsplit("/", 1)[-1]] = kwargs["json"]
            return httpx.Response(200, json={"ok": True}, request=httpx.Request("POST", url))

        def fake_get(url: str, **_kwargs: object) -> httpx.Response:
            return httpx.Response(200, json={"ok": True, "message": {}}, request=httpx.Request("GET", url))

        monkeypatch.setattr(slack_http.httpx, "post", fake_post)
        monkeypatch.setattr(slack_http.httpx, "get", fake_get)
        backend = SlackBotBackend(bot_token="xoxb-test")

        backend.react(channel="C", ts="1.2", emoji="tada")

        assert captured["reactions.add"] == {"channel": "C", "timestamp": "1.2", "name": "tada"}


def test_slack_auth_test_returns_raw_response(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_post(url: str, **kwargs: object) -> httpx.Response:
        captured["url"] = url
        return httpx.Response(
            200,
            json={"ok": True, "user_id": "UBOT", "team": "T1"},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(slack_http.httpx, "post", fake_post)
    backend = SlackBotBackend(bot_token="xoxb-test")

    result = backend.auth_test()

    assert result["ok"] is True
    assert result["user_id"] == "UBOT"
    assert result["team"] == "T1"
    assert captured["url"] == "https://slack.com/api/auth.test"


def test_slack_auth_test_surfaces_ok_false(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_post(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(
            200,
            json={"ok": False, "error": "missing_scope"},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(slack_http.httpx, "post", fake_post)
    backend = SlackBotBackend(bot_token="xoxb-test")

    result = backend.auth_test()
    assert result["ok"] is False
    assert result["error"] == "missing_scope"


def test_slack_auth_test_returns_empty_when_no_token() -> None:
    assert SlackBotBackend(bot_token="").auth_test() == {}


def test_slack_auth_test_surfaces_granted_scopes_from_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """Slack reports granted OAuth scopes in the ``X-OAuth-Scopes`` *header*, not the JSON body.

    A scope guard built on ``auth_test()`` is dead in production unless the
    backend surfaces what the header carries. This test puts the scope ONLY in
    the header (never a fabricated JSON ``scopes`` field) and asserts it is
    surfaced under ``GRANTED_SCOPES_KEY``.
    """

    def fake_post(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"X-OAuth-Scopes": "chat:write,reactions:write,users:read"},
            json={"ok": True, "user_id": "UBOT"},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(slack_http.httpx, "post", fake_post)
    backend = SlackBotBackend(bot_token="xoxb-test")

    result = backend.auth_test()

    assert result["ok"] is True
    assert result["user_id"] == "UBOT"
    assert result[slack_scopes.GRANTED_SCOPES_KEY] == ["chat:write", "reactions:write", "users:read"]


def _stub_bot_with_bots_info(monkeypatch: pytest.MonkeyPatch, bots_info: RawAPIDict) -> list[str]:
    bots_info_calls: list[str] = []

    def fake_post(url: str, **kwargs: object) -> httpx.Response:
        body = {"ok": True, "user_id": "UBOT", "bot_id": "BBOT"}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        bots_info_calls.append(url)
        return httpx.Response(200, json=bots_info, request=httpx.Request("GET", url))

    monkeypatch.setattr(slack_http.httpx, "post", fake_post)
    monkeypatch.setattr(slack_http.httpx, "get", fake_get)
    return bots_info_calls


def test_slack_auth_test_names_the_bots_app_and_asks_bots_info_once(monkeypatch: pytest.MonkeyPatch) -> None:
    bots_info_calls = _stub_bot_with_bots_info(monkeypatch, {"ok": True, "bot": {"app_id": "A0APP"}})
    backend = SlackBotBackend(bot_token="xoxb-test")

    first, second = backend.auth_test(), backend.auth_test()

    assert (first["app_id"], second["app_id"]) == ("A0APP", "A0APP")
    assert bots_info_calls == ["https://slack.com/api/bots.info"]


def test_slack_auth_test_leaves_the_app_unnamed_when_bots_info_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_bot_with_bots_info(monkeypatch, {"ok": False, "error": "missing_scope"})

    result = SlackBotBackend(bot_token="xoxb-test").auth_test()

    assert result["ok"] is True
    assert "app_id" not in result


def test_slack_auth_test_surfaces_empty_scopes_when_header_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_post(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(
            200,
            json={"ok": True, "user_id": "UBOT"},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(slack_http.httpx, "post", fake_post)
    backend = SlackBotBackend(bot_token="xoxb-test")

    assert backend.auth_test()[slack_scopes.GRANTED_SCOPES_KEY] == []


def test_slack_post_returns_empty_when_no_token() -> None:
    backend = SlackBotBackend(bot_token="")
    assert backend.post_message(channel="C", text="hi") == {}
    assert backend.react(channel="C", ts="1", emoji="tada") == {}


def test_slack_resolve_user_id_via_lookup_by_email(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        params = kwargs["params"]
        if "lookupByEmail" in url and params == {"email": "alice@example.com"}:
            return httpx.Response(
                200,
                json={"ok": True, "user": {"id": "U999"}},
                request=httpx.Request("GET", url),
            )
        return httpx.Response(200, json={"ok": False}, request=httpx.Request("GET", url))

    monkeypatch.setattr(slack_http.httpx, "get", fake_get)
    backend = SlackBotBackend(bot_token="xoxb-test")

    assert backend.resolve_user_id("alice@example.com") == "U999"


def test_slack_resolve_user_id_falls_back_to_user_list(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        if "users.list" in url:
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "members": [
                        {"id": "U1", "name": "bob", "real_name": "Bob"},
                        {"id": "U2", "name": "alice", "real_name": "Alice"},
                    ],
                },
                request=httpx.Request("GET", url),
            )
        return httpx.Response(200, json={"ok": False}, request=httpx.Request("GET", url))

    monkeypatch.setattr(slack_http.httpx, "get", fake_get)
    backend = SlackBotBackend(bot_token="xoxb-test")

    assert backend.resolve_user_id("@alice") == "U2"


def test_slack_resolve_user_id_returns_empty_on_no_match(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "members": []}, request=httpx.Request("GET", url))

    monkeypatch.setattr(slack_http.httpx, "get", fake_get)
    backend = SlackBotBackend(bot_token="xoxb-test")

    assert backend.resolve_user_id("ghost") == ""


def test_slack_resolve_user_id_empty_handle_returns_empty() -> None:
    backend = SlackBotBackend(bot_token="xoxb-test")
    assert backend.resolve_user_id("@") == ""


def test_slack_resolve_usergroup_id_reads_usergroups_list(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        if url.endswith("/usergroups.list"):
            return httpx.Response(
                200,
                json={"ok": True, "usergroups": [{"id": "S0REVIEWERS", "handle": "reviewers"}]},
                request=httpx.Request("GET", url),
            )
        return httpx.Response(200, json={"ok": False}, request=httpx.Request("GET", url))

    monkeypatch.setattr(slack_http.httpx, "get", fake_get)
    backend = SlackBotBackend(bot_token="xoxb-test")

    assert backend.resolve_usergroup_id("@reviewers") == "S0REVIEWERS"
    assert backend.resolve_user_id("reviewers") == ""


def test_slack_inbound_methods_return_empty_until_socket_mode_enqueues() -> None:
    backend = SlackBotBackend(bot_token="xoxb-test")
    assert backend.fetch_mentions() == []
    assert backend.fetch_reactions() == []


def test_slack_fetch_mentions_drains_enqueued_events() -> None:
    backend = SlackBotBackend(bot_token="xoxb-test")
    backend.inbound.enqueue_mention({"text": "hi", "ts": "1.0"})
    backend.inbound.enqueue_mention({"text": "hello", "ts": "2.0"})

    first = backend.fetch_mentions()
    second = backend.fetch_mentions()

    assert [e["ts"] for e in first] == ["1.0", "2.0"]
    assert [e["ts"] for e in second] == ["1.0", "2.0"]


def test_slack_fetch_reactions_non_destructive_across_scanners_in_tick() -> None:
    backend = SlackBotBackend(bot_token="")
    backend.inbound.enqueue_reaction({"reaction": "no_entry_sign", "event_ts": "9.1"})

    review_intent = backend.fetch_reactions()
    red_card = backend.fetch_reactions()

    assert [e["event_ts"] for e in review_intent] == ["9.1"]
    assert [e["event_ts"] for e in red_card] == ["9.1"]


def test_slack_fetch_mentions_non_destructive_across_scanners_in_tick() -> None:
    backend = SlackBotBackend(bot_token="")
    backend.inbound.enqueue_mention({"text": "@bot", "ts": "9.2"})

    mentions_scanner = backend.fetch_mentions()
    review_intent = backend.fetch_mentions()

    assert [e["ts"] for e in mentions_scanner] == ["9.2"]
    assert [e["ts"] for e in review_intent] == ["9.2"]


def test_slack_fetch_mentions_concurrent_consumers_each_see_event() -> None:
    backend = SlackBotBackend(bot_token="")
    backend.inbound.enqueue_mention({"text": "@bot", "ts": "9.3"})

    barrier = threading.Barrier(3)

    def consume() -> list[str]:
        barrier.wait()
        return [str(e["ts"]) for e in backend.fetch_mentions()]

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: consume(), range(3)))

    assert all(r == ["9.3"] for r in results)


def test_slack_fetch_mentions_begin_tick_rolls_batch() -> None:
    backend = SlackBotBackend(bot_token="")
    backend.inbound.enqueue_mention({"text": "first tick", "ts": "10.0"})

    assert [e["ts"] for e in backend.fetch_mentions()] == ["10.0"]

    # An arrival after this tick's first snapshot is buffered for the NEXT tick;
    # the frozen batch is re-served idempotently until the tick boundary.
    backend.inbound.enqueue_mention({"text": "second tick", "ts": "11.0"})
    assert [e["ts"] for e in backend.fetch_mentions()] == ["10.0"]

    # The explicit tick boundary rolls the buffered arrival in as the new batch.
    backend.inbound.begin_tick()
    assert [e["ts"] for e in backend.fetch_mentions()] == ["11.0"]
    assert [e["ts"] for e in backend.fetch_mentions()] == ["11.0"]


def test_slack_fetch_mentions_mid_tick_arrival_not_seen_by_only_some_scanners() -> None:
    # The guarantee: an event that arrives BETWEEN two scanners' snapshots
    # in the same tick must not be seen by only the later scanner. The batch is
    # frozen at the tick's first snapshot, so every scanner sharing the backend
    # reads the identical batch; the mid-tick arrival lands in the next tick.
    backend = SlackBotBackend(bot_token="")
    backend.inbound.enqueue_mention({"text": "a", "ts": "1.0"})
    backend.inbound.enqueue_mention({"text": "b", "ts": "2.0"})

    scanner_one = backend.fetch_mentions()  # first scanner freezes the batch
    backend.inbound.enqueue_mention({"text": "c", "ts": "3.0"})  # arrives mid-tick
    scanner_two = backend.fetch_mentions()  # second scanner in the SAME tick

    assert [e["ts"] for e in scanner_one] == ["1.0", "2.0"]
    assert [e["ts"] for e in scanner_two] == ["1.0", "2.0"]
    assert scanner_one == scanner_two

    # The mid-tick arrival surfaces only on the next tick, for every scanner.
    backend.inbound.begin_tick()
    assert [e["ts"] for e in backend.fetch_mentions()] == ["3.0"]


def test_slack_exposes_app_token_and_user_id() -> None:
    backend = SlackBotBackend(bot_token="xoxb-test", app_token="xapp-test", user_id="U123")
    assert backend.app_token == "xapp-test"
    assert backend.user_id == "U123"


def test_slack_open_dm_returns_channel_id(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_post(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(
            200,
            json={"ok": True, "channel": {"id": "D9XYZ"}},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(slack_http.httpx, "post", fake_post)
    backend = SlackBotBackend(bot_token="xoxb-test")

    assert backend.open_dm("U01ABCD1234") == "D9XYZ"


def test_slack_open_dm_returns_empty_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_post(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(200, json={"ok": False}, request=httpx.Request("POST", url))

    monkeypatch.setattr(slack_http.httpx, "post", fake_post)
    backend = SlackBotBackend(bot_token="xoxb-test")

    assert backend.open_dm("U01ABCD1234") == ""


def test_slack_get_reactions_returns_emoji_names(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": True,
                "message": {
                    "reactions": [
                        {"name": "white_check_mark", "users": ["U1"], "count": 1},
                        {"name": "eyes", "users": ["U2"], "count": 1},
                    ],
                },
            },
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(slack_http.httpx, "get", fake_get)
    backend = SlackBotBackend(bot_token="xoxb-test")

    assert backend.get_reactions(channel="C1", ts="123.456") == ["white_check_mark", "eyes"]


def test_slack_get_reactions_returns_empty_when_no_reactions(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(
            200,
            json={"ok": True, "message": {}},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(slack_http.httpx, "get", fake_get)
    backend = SlackBotBackend(bot_token="xoxb-test")

    assert backend.get_reactions(channel="C1", ts="123.456") == []


def test_slack_get_without_a_token_fails_loud() -> None:
    backend = SlackBotBackend(bot_token="")
    with pytest.raises(SlackTokenMissingError, match=r"reactions\.get"):
        backend.get_reactions(channel="C1", ts="123")


def test_slack_get_reactions_skips_non_dict_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": True,
                "message": {
                    "reactions": [
                        "garbage",
                        {"name": "eyes"},
                        {"name": 42},  # name not a string
                    ],
                },
            },
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(slack_http.httpx, "get", fake_get)
    backend = SlackBotBackend(bot_token="xoxb-test")

    assert backend.get_reactions(channel="C1", ts="123") == ["eyes"]


def test_slack_get_reactions_returns_empty_when_reactions_not_list(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(
            200,
            json={"ok": True, "message": {"reactions": "not-a-list"}},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(slack_http.httpx, "get", fake_get)
    backend = SlackBotBackend(bot_token="xoxb-test")

    assert backend.get_reactions(channel="C1", ts="123") == []


def test_slack_get_reactions_returns_empty_when_get_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(200, json={"ok": False}, request=httpx.Request("GET", url))

    monkeypatch.setattr(slack_http.httpx, "get", fake_get)
    backend = SlackBotBackend(bot_token="xoxb-test")

    assert backend.get_reactions(channel="C1", ts="123") == []


def test_slack_resolve_bot_id_caches_result(monkeypatch: pytest.MonkeyPatch) -> None:
    call_count = 0

    def fake_post(url: str, **kwargs: object) -> httpx.Response:
        nonlocal call_count
        if "auth.test" in url:
            call_count += 1
            return httpx.Response(200, json={"ok": True, "user_id": "UBOT"}, request=httpx.Request("POST", url))
        return httpx.Response(200, json={"ok": True}, request=httpx.Request("POST", url))

    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "messages": []}, request=httpx.Request("GET", url))

    monkeypatch.setattr(slack_http.httpx, "post", fake_post)
    monkeypatch.setattr(slack_http.httpx, "get", fake_get)
    backend = SlackBotBackend(bot_token="xoxb-test", user_id="U1")

    backend.fetch_thread_replies(channel="D1", thread_ts="1.0")
    backend.fetch_thread_replies(channel="D1", thread_ts="1.0")
    assert call_count == 1


def test_slack_resolve_bot_id_returns_empty_on_api_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_post(url: str, **kwargs: object) -> httpx.Response:
        if "auth.test" in url:
            return httpx.Response(200, json={"ok": False}, request=httpx.Request("POST", url))
        return httpx.Response(200, json={"ok": True}, request=httpx.Request("POST", url))

    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(
            200,
            json={"ok": True, "messages": [{"user": "UHUMAN", "text": "x", "ts": "1.0"}]},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(slack_http.httpx, "post", fake_post)
    monkeypatch.setattr(slack_http.httpx, "get", fake_get)
    backend = SlackBotBackend(bot_token="xoxb-test", user_id="U1")

    replies = backend.fetch_thread_replies(channel="D1", thread_ts="1.0")
    assert len(replies) == 1


def test_slack_post_reply_includes_thread_ts(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_post(url: str, **kwargs: object) -> httpx.Response:
        captured["json"] = kwargs["json"]
        return httpx.Response(200, json={"ok": True}, request=httpx.Request("POST", url))

    monkeypatch.setattr(slack_http.httpx, "post", fake_post)
    backend = SlackBotBackend(bot_token="xoxb-test")

    backend.post_reply(channel="C", ts="1.0", text="reply")

    assert captured["json"] == {"channel": "C", "thread_ts": "1.0", "text": "reply"}


def test_slack_resolve_user_id_returns_empty_when_members_not_list(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "members": "not-a-list"}, request=httpx.Request("GET", url))

    monkeypatch.setattr(slack_http.httpx, "get", fake_get)
    backend = SlackBotBackend(bot_token="xoxb-test")

    assert backend.resolve_user_id("alice") == ""


def test_slack_fetch_channel_history_returns_messages_with_channel_stamped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``fetch_channel_history`` polls ``conversations.history`` and stamps channel.

    The SlackBroadcastsScanner wiring depends on the messaging backend
    exposing a per-channel history fetcher. The bot path returns the
    raw messages list with ``channel`` stamped so downstream consumers
    don't have to thread the channel argument back in.
    """
    captured: dict[str, object] = {}

    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        captured["url"] = url
        captured["params"] = kwargs.get("params")
        return httpx.Response(
            200,
            json={
                "ok": True,
                "messages": [
                    {"user": "UA", "text": "MR https://gitlab.example.com/team/p/-/merge_requests/1", "ts": "10.0"},
                    {"user": "UB", "text": "another", "ts": "20.0"},
                ],
            },
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(slack_http.httpx, "get", fake_get)
    backend = SlackBotBackend(bot_token="xoxb-test")

    messages = backend.fetch_channel_history(channel="C0DEMOCHAN1", limit=10)

    assert "conversations.history" in str(captured["url"])
    assert [m["ts"] for m in messages] == ["10.0", "20.0"]
    assert all(m["channel"] == "C0DEMOCHAN1" for m in messages)


def test_slack_fetch_channel_history_returns_empty_on_non_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(200, json={"ok": False, "error": "channel_not_found"}, request=httpx.Request("GET", url))

    monkeypatch.setattr(slack_http.httpx, "get", fake_get)
    backend = SlackBotBackend(bot_token="xoxb-test")

    assert backend.fetch_channel_history(channel="C404") == []


def test_slack_fetch_channel_history_returns_empty_without_channel() -> None:
    backend = SlackBotBackend(bot_token="xoxb-test")
    assert backend.fetch_channel_history(channel="") == []


def test_slack_fetch_thread_replies_returns_thread_with_channel_stamped(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        _ = kwargs
        assert url.endswith("/conversations.replies")
        return httpx.Response(
            200,
            json={"ok": True, "messages": [{"ts": "root.ts", "text": "q"}, {"ts": "r1", "text": "a"}]},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(slack_http.httpx, "get", fake_get)
    backend = SlackBotBackend(bot_token="xoxb-test")

    replies = backend.fetch_thread_replies(channel="D1", thread_ts="root.ts")

    assert [r["ts"] for r in replies] == ["root.ts", "r1"]
    assert all(r["channel"] == "D1" for r in replies)


def test_slack_fetch_thread_replies_raises_on_a_refused_read(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(200, json={"ok": False, "error": "thread_not_found"}, request=httpx.Request("GET", url))

    monkeypatch.setattr(slack_http.httpx, "get", fake_get)
    backend = SlackBotBackend(bot_token="xoxb-test")

    with pytest.raises(SlackReadRefusedError, match="thread_not_found"):
        backend.fetch_thread_replies(channel="D1", thread_ts="root.ts")


def _auth_test_ok(url: str, **kwargs: object) -> httpx.Response:
    _ = kwargs
    return httpx.Response(200, json={"ok": True, "user_id": "UBOT"}, request=httpx.Request("POST", url))


def _replies_by_bearer(by_token: dict[str, dict[str, object]], asked: list[str]) -> object:
    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        assert url.endswith("/conversations.replies")
        bearer = cast("dict[str, str]", kwargs["headers"])["Authorization"].removeprefix("Bearer ")
        asked.append(bearer)
        return httpx.Response(200, json=by_token[bearer], request=httpx.Request("GET", url))

    return fake_get


def test_slack_fetch_thread_replies_reads_through_the_user_token_when_the_bot_is_not_in_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []
    thread = [{"ts": f"1700000000.00010{i}", "text": f"m{i}"} for i in range(8)]
    by_token: dict[str, dict[str, object]] = {
        "xoxb-bot": {"ok": False, "error": "not_in_channel"},
        "xoxp-user": {"ok": True, "messages": thread},
    }
    monkeypatch.setattr(slack_http.httpx, "get", _replies_by_bearer(by_token, asked))
    monkeypatch.setattr(slack_http.httpx, "post", _auth_test_ok)
    backend = SlackBotBackend(bot_token="xoxb-bot", user_token="xoxp-user")

    replies = backend.fetch_thread_replies(channel="C_TEAM", thread_ts="1700000000.000100")

    assert len(replies) == 8
    assert asked == ["xoxb-bot", "xoxp-user"]


def test_slack_fetch_thread_replies_without_any_token_fails_loud(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []
    monkeypatch.setattr(slack_http.httpx, "get", _replies_by_bearer({}, asked))
    backend = SlackBotBackend()

    with pytest.raises(SlackTokenMissingError, match="no Slack token configured"):
        backend.fetch_thread_replies(channel="C1", thread_ts="root.ts")

    assert asked == []


def test_slack_resolve_user_id_skips_non_dict_members(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": True,
                "members": [
                    "garbage",
                    {"id": 42, "name": "alice"},  # id not a string
                    {"id": "U99", "name": "alice"},
                ],
            },
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(slack_http.httpx, "get", fake_get)
    backend = SlackBotBackend(bot_token="xoxb-test")

    assert backend.resolve_user_id("alice") == "U99"


def test_noop_cannot_identify_a_human_user() -> None:
    with pytest.raises(RuntimeError, match="noop_messaging_backend"):
        NoopMessagingBackend().is_human_user("UPEER001")
