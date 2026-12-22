"""The public replay iterator reads bounded slices in forward order."""

import time

import pytest

from teatree.backends.slack import http as slack_http
from teatree.backends.slack.bot import SlackBotBackend
from teatree.backends.slack.bot_errors import SlackReadRefusedError
from teatree.slack_catchup import catch_up
from teatree.slack_catchup.window import CatchUpRefusedError
from teatree.types import RawAPIDict
from tests.integration.slack_bridge_e2e.conftest import FakeSlackTransport, serve_history


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> FakeSlackTransport:
    fake = FakeSlackTransport()
    monkeypatch.setattr(slack_http.httpx, "post", fake.post)
    monkeypatch.setattr(slack_http.httpx, "get", fake.get)
    return fake


def test_each_next_reads_one_full_slice(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = FakeSlackTransport()
    monkeypatch.setattr(slack_http.httpx, "post", transport.post)
    monkeypatch.setattr(slack_http.httpx, "get", transport.get)
    now = time.time()
    old, recent = f"{now - 2 * 86400 + 30:.6f}", f"{now - 30:.6f}"
    serve_history(
        transport,
        [{"ts": old, "user": "U_HUMAN", "text": "old"}, {"ts": recent, "user": "U_HUMAN", "text": "recent"}],
    )
    backend = SlackBotBackend(bot_token="xoxb-bot", user_id="U_HUMAN")
    delivered: list[RawAPIDict] = []

    def deliver(event: RawAPIDict) -> bool:
        delivered.append(event)
        return True

    replay = catch_up(backend, alive_at=now - 2 * 86400, deliver=deliver)
    assert transport.calls_to("conversations.history") == []
    first = next(replay)
    assert len(transport.calls_to("conversations.history")) == 1
    remaining = list(replay)

    assert [event["ts"] for event in delivered] == [old, recent]
    assert first.caught_up_to < remaining[-1].caught_up_to
    assert all(item.delivered in {0, 1} for item in [first, *remaining])


def test_refused_history_page_cap_delivers_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = FakeSlackTransport()
    monkeypatch.setattr(slack_http.httpx, "post", transport.post)
    monkeypatch.setattr(slack_http.httpx, "get", transport.get)
    transport.default_responses["conversations.history"] = {
        "ok": True,
        "messages": [],
        "response_metadata": {"next_cursor": "more"},
    }
    backend = SlackBotBackend(bot_token="xoxb-bot", user_id="U_HUMAN")
    delivered: list[RawAPIDict] = []

    def deliver(event: RawAPIDict) -> bool:
        delivered.append(event)
        return True

    with pytest.raises(SlackReadRefusedError, match="page_cap_reached"):
        list(catch_up(backend, alive_at=time.time() - 180, deliver=deliver))

    assert delivered == []


def test_messages_within_one_slice_deliver_oldest_first(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = FakeSlackTransport()
    monkeypatch.setattr(slack_http.httpx, "post", transport.post)
    monkeypatch.setattr(slack_http.httpx, "get", transport.get)
    now = time.time()
    older, newer = f"{now - 90:.6f}", f"{now - 30:.6f}"
    serve_history(
        transport,
        [{"ts": newer, "user": "U_HUMAN", "text": "new"}, {"ts": older, "user": "U_HUMAN", "text": "old"}],
    )
    backend = SlackBotBackend(bot_token="xoxb-bot", user_id="U_HUMAN")
    delivered: list[RawAPIDict] = []

    def deliver(event: RawAPIDict) -> bool:
        delivered.append(event)
        return True

    list(catch_up(backend, alive_at=now - 180, deliver=deliver))

    assert [event["ts"] for event in delivered] == [older, newer]


def test_refused_replies_page_cap_delivers_nothing(transport: FakeSlackTransport) -> None:
    now = time.time()
    root = f"{now - 90:.6f}"
    serve_history(
        transport,
        [{"ts": root, "user": "U_HUMAN", "text": "root"}],
        {root: [{"ts": f"{now - 30:.6f}", "user": "U_HUMAN", "text": "reply"}]},
    )
    transport.handlers["conversations.replies"] = lambda _params, _headers: {
        "ok": True,
        "messages": [],
        "response_metadata": {"next_cursor": "more"},
    }
    delivered: list[RawAPIDict] = []

    with pytest.raises(SlackReadRefusedError, match="page_cap_reached"):
        list(
            catch_up(
                SlackBotBackend(bot_token="xoxb-bot", user_id="U_HUMAN"),
                alive_at=now - 180,
                deliver=lambda event: delivered.append(event) or True,
            )
        )

    assert len(transport.calls_to("conversations.replies")) == 40
    assert delivered == []


def test_a_deleted_followed_thread_leaves_the_owner_dm_and_a_live_thread_delivered_on_every_slice(
    transport: FakeSlackTransport,
) -> None:
    now = time.time()
    dm_ts, reply_ts = f"{now - 30:.6f}", f"{now - 20:.6f}"
    deleted_root, live_root = f"{now - 3 * 86400:.6f}", f"{now - 2 * 86400:.6f}"
    serve_history(
        transport,
        [{"ts": dm_ts, "user": "U_HUMAN", "text": "ping"}],
        {live_root: [{"ts": reply_ts, "user": "U_HUMAN"}]},
        refused={deleted_root: "thread_not_found"},
    )
    delivered: list[RawAPIDict] = []

    slices = list(
        catch_up(
            SlackBotBackend(bot_token="xoxb-bot", user_id="U_HUMAN"),
            alive_at=now - 2 * 86400,
            deliver=lambda event: delivered.append(event) or True,
            scope={"threads": (("C_GONE", deleted_root), ("C_LIVE", live_root))},
        )
    )

    assert [(event["ts"], event["channel"]) for event in delivered] == [(dm_ts, "D-USER"), (reply_ts, "C_LIVE")]
    assert [item.delivered for item in slices] == [0, 0, 2]


def test_refused_membership_page_cap_delivers_nothing(transport: FakeSlackTransport) -> None:
    now = time.time()
    serve_history(transport, [{"ts": f"{now - 30:.6f}", "user": "U_HUMAN", "text": "dm"}])
    transport.default_responses["users.conversations"] = {
        "ok": True,
        "channels": [{"id": "C_MEMBER"}],
        "response_metadata": {"next_cursor": "more"},
    }
    delivered: list[RawAPIDict] = []

    with pytest.raises(SlackReadRefusedError, match="page_cap_reached"):
        list(
            catch_up(
                SlackBotBackend(bot_token="xoxb-bot", user_token="xoxp-user", user_id="U_HUMAN"),
                alive_at=now - 180,
                deliver=lambda event: delivered.append(event) or True,
            )
        )

    assert len(transport.calls_to("users.conversations")) == 20
    assert delivered == []


def test_a_reaction_history_past_the_page_cap_is_cut_and_logged_and_the_window_still_delivers(
    transport: FakeSlackTransport, caplog: pytest.LogCaptureFixture
) -> None:
    now = time.time()
    stamp = f"{now - 30:.6f}"
    serve_history(transport, [{"ts": stamp, "user": "U_HUMAN", "text": "dm"}])
    transport.default_responses["users.conversations"] = {"ok": True, "channels": [{"id": "C_MEMBER"}]}
    transport.default_responses["search.messages"] = {
        "ok": True,
        "messages": {
            "matches": [{"ts": stamp, "user": "U_OTHER", "text": "<@U_HUMAN> hi", "channel": {"id": "C_MEMBER"}}],
            "paging": {"pages": 1},
        },
    }
    transport.default_responses["reactions.list"] = {
        "ok": True,
        "items": [
            {
                "type": "message",
                "channel": "C_MEMBER",
                "message": {"ts": stamp, "reactions": [{"name": "eyes", "users": ["U_HUMAN"]}]},
            }
        ],
        "response_metadata": {"next_cursor": "older"},
    }
    delivered: list[RawAPIDict] = []

    with caplog.at_level("WARNING"):
        list(
            catch_up(
                SlackBotBackend(bot_token="xoxb-bot", user_token="xoxp-user", user_id="U_HUMAN"),
                alive_at=now - 180,
                deliver=lambda event: delivered.append(event) or True,
            )
        )

    assert len(transport.calls_to("reactions.list")) == 20
    kinds = {(event["type"], event.get("channel")) for event in delivered}
    assert ("app_mention", "C_MEMBER") in kinds
    assert ("reaction_added", None) in kinds
    assert "truncated" in caplog.text


def test_refused_search_page_cap_delivers_nothing(transport: FakeSlackTransport) -> None:
    now = time.time()
    serve_history(transport, [{"ts": f"{now - 30:.6f}", "user": "U_HUMAN", "text": "dm"}])
    transport.default_responses["users.conversations"] = {"ok": True, "channels": [{"id": "C_MEMBER"}]}
    transport.default_responses["search.messages"] = {"ok": True, "messages": {"matches": [], "paging": {"pages": 101}}}
    delivered: list[RawAPIDict] = []

    with pytest.raises(CatchUpRefusedError, match=r"search\.messages page cap reached"):
        list(
            catch_up(
                SlackBotBackend(bot_token="xoxb-bot", user_token="xoxp-user", user_id="U_HUMAN"),
                alive_at=now - 180,
                deliver=lambda event: delivered.append(event) or True,
            )
        )

    assert len(transport.calls_to("search.messages")) == 100
    assert delivered == []


def test_search_second_page_delivers_member_channel_match(transport: FakeSlackTransport) -> None:
    now = time.time()
    stamp = f"{now - 30:.6f}"
    transport.default_responses["users.conversations"] = {"ok": True, "channels": [{"id": "C_MEMBER"}]}
    transport.handlers["search.messages"] = lambda params, _headers: {
        "ok": True,
        "messages": {
            "matches": [{"ts": stamp, "user": "U_OTHER", "channel": {"id": "C_MEMBER"}}] if params["page"] == 2 else [],
            "paging": {"pages": 2},
        },
    }
    transport.default_responses["reactions.list"] = {"ok": True, "items": []}
    delivered: list[RawAPIDict] = []

    list(
        catch_up(
            SlackBotBackend(bot_token="xoxb-bot", user_token="xoxp-user", user_id="U_HUMAN"),
            alive_at=now - 180,
            deliver=lambda event: delivered.append(event) or True,
        )
    )

    assert [call.payload["page"] for call in transport.calls_to("search.messages")] == [1, 2]
    assert [(event["type"], event["channel"]) for event in delivered] == [("app_mention", "C_MEMBER")]


def test_the_downtime_search_looks_for_the_bots_mention_not_the_humans(transport: FakeSlackTransport) -> None:
    now = time.time()
    transport.default_responses["users.conversations"] = {"ok": True, "channels": [{"id": "C_MEMBER"}]}
    transport.default_responses["search.messages"] = {"ok": True, "messages": {"matches": [], "paging": {"pages": 1}}}
    transport.default_responses["reactions.list"] = {"ok": True, "items": []}

    list(
        catch_up(
            SlackBotBackend(bot_token="xoxb-bot", user_token="xoxp-user", user_id="U_HUMAN"),
            alive_at=now - 180,
            deliver=lambda _event: True,
        )
    )

    (search,) = transport.calls_to("search.messages")
    assert search.payload["query"].startswith("<@B_BOT> ")


def test_a_bot_with_no_user_id_refuses_the_search_instead_of_searching_a_blank_mention(
    transport: FakeSlackTransport,
) -> None:
    now = time.time()
    transport.default_responses["auth.test"] = {"ok": True, "bot_id": "B_BOT"}
    transport.default_responses["users.conversations"] = {"ok": True, "channels": [{"id": "C_MEMBER"}]}

    with pytest.raises(CatchUpRefusedError, match="bot"):
        list(
            catch_up(
                SlackBotBackend(bot_token="xoxb-bot", user_token="xoxp-user", user_id="U_HUMAN"),
                alive_at=now - 180,
                deliver=lambda _event: True,
            )
        )

    assert transport.calls_to("search.messages") == []


def test_reaction_before_oldest_is_not_delivered(transport: FakeSlackTransport) -> None:
    now = time.time()
    transport.default_responses["users.conversations"] = {"ok": True, "channels": [{"id": "C_MEMBER"}]}
    transport.default_responses["search.messages"] = {"ok": True, "messages": {"matches": [], "paging": {"pages": 1}}}
    transport.default_responses["reactions.list"] = {
        "ok": True,
        "items": [
            {
                "type": "message",
                "channel": "C_MEMBER",
                "message": {"ts": f"{now - 86400 - 300:.6f}", "reactions": [{"name": "eyes", "users": ["U_HUMAN"]}]},
            }
        ],
    }
    delivered: list[RawAPIDict] = []

    list(
        catch_up(
            SlackBotBackend(bot_token="xoxb-bot", user_token="xoxp-user", user_id="U_HUMAN"),
            alive_at=now - 180,
            deliver=lambda event: delivered.append(event) or True,
        )
    )

    assert transport.calls_to("reactions.list")
    assert delivered == []
