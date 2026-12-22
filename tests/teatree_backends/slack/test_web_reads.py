"""Branch coverage for Slack web reads and shared retry decisions."""

from collections.abc import Callable

import pytest

from teatree.backends.slack.bot import SlackBotBackend
from teatree.backends.slack.bot_errors import SlackReadRefusedError
from teatree.backends.slack.dm_history import read_thread_replies
from teatree.backends.slack.web_reads import (
    _MAX_USER_PAGES,
    Getter,
    read_channel_history_or_refuse,
    resolve_unique_active_user_id,
    resolve_user_id,
    resolve_usergroup_id,
)
from teatree.types import ChannelReadRefusedError, RawAPIDict
from tests._review_nag_members import active_member as _active_user


def _members_page(members: list[RawAPIDict], next_cursor: str = "") -> RawAPIDict:
    data: RawAPIDict = {"ok": True, "members": members}
    if next_cursor:
        data["response_metadata"] = {"next_cursor": next_cursor}
    return data


class TestResolveUniqueActiveUserId:
    def test_empty_handle_never_reads_directory(self) -> None:
        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            raise AssertionError(method)

        assert resolve_unique_active_user_id(get=get, handle=" @ ") == ""

    def test_page_cap_fails_closed_for_a_partial_unique_match(self) -> None:
        calls = 0

        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            nonlocal calls
            calls += 1
            members = [_active_user("UPEER001", "peer")] if calls == 1 else []
            return _members_page(members, next_cursor="more")

        assert resolve_unique_active_user_id(get=get, handle="peer") == ""
        assert calls == _MAX_USER_PAGES

    def test_user_id_resolves_only_for_active_non_guest_member(self) -> None:
        members = [_active_user("UACTIVE", "peer"), {**_active_user("UGUEST", "guest"), "is_restricted": True}]

        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            return _members_page(members)

        assert resolve_unique_active_user_id(get=get, handle="UACTIVE") == "UACTIVE"
        assert resolve_unique_active_user_id(get=get, handle="UGUEST") == ""

    def test_display_name_matches_casefolded_handle(self) -> None:
        member = {**_active_user("UPEER00", "other"), "profile": {"display_name": "Review Peer"}}

        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            return _members_page([member])

        assert resolve_unique_active_user_id(get=get, handle="@review PEER") == "UPEER00"

    def test_app_user_is_not_an_active_reviewer(self) -> None:
        member = {**_active_user("UAPP", "peer"), "is_app_user": True}

        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            return _members_page([member])

        assert resolve_unique_active_user_id(get=get, handle="peer") == ""

    def test_single_channel_guest_is_not_mentioned(self) -> None:
        member = {**_active_user("UGUEST01", "peer"), "is_ultra_restricted": True}

        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            return _members_page([member])

        assert resolve_unique_active_user_id(get=get, handle="peer") == ""

    def test_unknown_deleted_status_is_not_active(self) -> None:
        member = _active_user("UPEER001", "peer")
        del member["deleted"]

        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            return _members_page([member])

        assert resolve_unique_active_user_id(get=get, handle="peer") == ""

    def test_unique_active_match_ignores_deactivated_duplicate(self) -> None:
        members = [_active_user("UPEER00", "peer"), {**_active_user("UDEAD00", "peer"), "deleted": True}]

        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            return _members_page(members)

        assert resolve_unique_active_user_id(get=get, handle="peer") == "UPEER00"

    def test_two_active_matches_are_ambiguous_across_pages(self) -> None:
        pages = {
            "": _members_page([_active_user("UONE", "peer")], next_cursor="next"),
            "next": _members_page([_active_user("UTWO", "peer")]),
        }

        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            return pages[str(params.get("cursor", ""))]

        assert resolve_unique_active_user_id(get=get, handle="peer") == ""

    def test_bot_guest_and_unknown_status_are_never_a_match(self) -> None:
        members = [
            {**_active_user("UBOT", "peer"), "is_bot": True},
            {**_active_user("UGUEST", "peer"), "is_restricted": True},
            {"id": "UUNKNOWN", "name": "peer", "deleted": False},
        ]

        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            return _members_page(members)

        assert resolve_unique_active_user_id(get=get, handle="peer") == ""

    def test_unreadable_directory_raises_instead_of_looking_empty(self) -> None:
        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            return {"ok": False, "error": "missing_scope"}

        with pytest.raises(RuntimeError, match="could not be read"):
            resolve_unique_active_user_id(get=get, handle="peer")


class TestResolveUserId:
    def test_empty_handle_short_circuits(self) -> None:
        assert resolve_user_id(get=lambda method, params, *, token="": {}, handle="@") == ""

    def test_email_handle_uses_lookup_by_email(self) -> None:
        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            assert method == "users.lookupByEmail"
            return {"ok": True, "user": {"id": "U9"}}

        assert resolve_user_id(get=get, handle="alice@example.com") == "U9"

    def test_matches_on_first_page(self) -> None:
        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            return _members_page([{"name": "alice", "id": "U1"}])

        assert resolve_user_id(get=get, handle="alice") == "U1"

    def test_follows_cursor_to_a_later_page(self) -> None:
        pages = {
            "": _members_page([{"name": "bob", "id": "U1"}], next_cursor="p2"),
            "p2": _members_page([{"name": "alice", "id": "U2"}]),
        }

        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            assert method == "users.list"
            return pages[str(params.get("cursor", ""))]

        assert resolve_user_id(get=get, handle="@alice") == "U2"

    def test_absent_handle_returns_empty_after_exhausting_pages(self) -> None:
        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            return _members_page([{"name": "bob", "id": "U1"}])

        assert resolve_user_id(get=get, handle="alice") == ""

    def test_malformed_members_page_does_not_crash(self) -> None:
        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            return {"ok": True, "members": "nope"}

        assert resolve_user_id(get=get, handle="alice") == ""

    def test_page_cap_bounds_the_walk(self) -> None:
        calls = 0

        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            nonlocal calls
            calls += 1
            return _members_page([{"name": "bob", "id": "U1"}], next_cursor="more")

        assert resolve_user_id(get=get, handle="alice") == ""
        assert calls == _MAX_USER_PAGES


def _usergroups(groups: object) -> RawAPIDict:
    return {"ok": True, "usergroups": groups}


class TestResolveUsergroupId:
    def test_a_group_id_is_returned_without_a_lookup(self) -> None:
        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            raise AssertionError(method)

        assert resolve_usergroup_id(get=get, handle="S0REVIEWERS") == "S0REVIEWERS"

    def test_a_display_name_is_not_a_handle(self) -> None:
        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            return _usergroups([{"id": "S0REVIEWERS", "handle": "reviewers", "name": "Reviewers"}])

        assert resolve_usergroup_id(get=get, handle="Reviewers") == ""

    def test_empty_handle_short_circuits(self) -> None:
        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            raise AssertionError(method)

        assert resolve_usergroup_id(get=get, handle="@") == ""

    def test_a_refused_listing_resolves_nothing(self) -> None:
        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            return {"ok": False, "error": "missing_scope", "usergroups": [{"id": "S0REVIEWERS", "handle": "reviewers"}]}

        assert resolve_usergroup_id(get=get, handle="reviewers") == ""

    def test_malformed_listing_does_not_crash(self) -> None:
        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            return _usergroups(["nope", {"handle": "reviewers", "id": 7}])

        assert resolve_usergroup_id(get=get, handle="reviewers") == ""


def _read_history(get: Getter) -> list[RawAPIDict]:
    return read_channel_history_or_refuse(get=get, channel="D1", token="xoxb-bot", user_token="xoxp-user")


def _read_thread(get: Getter) -> list[RawAPIDict]:
    return read_thread_replies(get=get, channel="D1", thread_ts="1.0", user_token="xoxp-user")


_READERS = [
    pytest.param(
        _read_history,
        "conversations.history",
        "xoxb-bot",
        ChannelReadRefusedError,
        id="history",
    ),
    pytest.param(
        _read_thread,
        "conversations.replies",
        "",
        SlackReadRefusedError,
        id="thread",
    ),
]


@pytest.mark.parametrize(("read", "method", "first_token", "refusal_type"), _READERS)
@pytest.mark.parametrize("error_code", ["not_in_channel", "channel_not_found"])
def test_history_and_thread_retry_membership_refusals(
    read: Callable[[Getter], list[RawAPIDict]],
    method: str,
    first_token: str,
    refusal_type: type[Exception],
    error_code: str,
) -> None:
    tokens: list[str] = []

    def get(request_method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
        assert request_method == method
        assert params["channel"] == "D1"
        tokens.append(token)
        if token == first_token:
            return {"ok": False, "error": error_code}
        return {"ok": True, "messages": [{"ts": "1.0"}]}

    assert read(get) == [{"ts": "1.0", "channel": "D1"}]
    assert tokens == [first_token, "xoxp-user"]


@pytest.mark.parametrize(("read", "method", "first_token", "refusal_type"), _READERS)
def test_history_and_thread_preserve_refusal_type(
    read: Callable[[Getter], list[RawAPIDict]],
    method: str,
    first_token: str,
    refusal_type: type[Exception],
) -> None:
    tokens: list[str] = []

    def get(request_method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
        assert request_method == method
        assert params["channel"] == "D1"
        tokens.append(token)
        return {"ok": False, "error": "is_archived"}

    with pytest.raises(refusal_type) as refused:
        read(get)

    assert type(refused.value) is refusal_type
    assert tokens == [first_token]


class TestHumanSlackUser:
    @pytest.mark.parametrize(
        ("member", "expected"),
        [
            ({"id": "UPEER001", "is_bot": True}, False),
            ({"id": "UPEER001", "is_bot": False, "is_app_user": True}, False),
            ({"id": "UPEER001", "is_bot": False, "is_restricted": True}, True),
            ({"id": "UPEER001", "is_bot": False, "deleted": True}, True),
        ],
    )
    def test_member_metadata_distinguishes_people_from_integrations(
        self, monkeypatch: pytest.MonkeyPatch, member: RawAPIDict, *, expected: bool
    ) -> None:
        backend = SlackBotBackend(bot_token="xoxb-test")

        def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
            assert method == "users.info"
            assert params == {"user": "UPEER001"}
            return {"ok": True, "user": member}

        monkeypatch.setattr(backend, "get", get)
        assert backend.is_human_user("UPEER001") is expected

    @pytest.mark.parametrize("user_id", ["BINTEGRATION", "USLACKBOT"])
    def test_known_integration_ids_need_no_directory_read(self, user_id: str) -> None:
        assert SlackBotBackend(bot_token="xoxb-test").is_human_user(user_id) is False

    @pytest.mark.parametrize(
        "body",
        [
            {"ok": False, "error": "missing_scope"},
            {"ok": True, "user": []},
            {"ok": True, "user": {"id": "UOTHER", "is_bot": False}},
            {"ok": True, "user": {"id": "UPEER001"}},
            {"ok": True, "user": {"id": "UPEER001", "is_bot": "false"}},
            {"ok": True, "user": {"id": "UPEER001", "is_bot": False, "is_app_user": "false"}},
        ],
    )
    def test_unreadable_or_incomplete_members_are_not_inferred_to_be_human(
        self, monkeypatch: pytest.MonkeyPatch, body: RawAPIDict
    ) -> None:
        backend = SlackBotBackend(bot_token="xoxb-test")
        monkeypatch.setattr(backend, "get", lambda *args, **kwargs: body)
        with pytest.raises(RuntimeError, match="could not be read"):
            backend.is_human_user("UPEER001")


def test_channel_history_collects_distinct_messages_up_to_the_requested_limit() -> None:
    pages: dict[str, RawAPIDict] = {
        "": {"ok": True, "messages": [{"ts": "3"}], "response_metadata": {"next_cursor": "p2"}},
        "p2": {"ok": True, "messages": [{"ts": "3"}, {"ts": "2"}], "response_metadata": {"next_cursor": "p3"}},
        "p3": {"ok": True, "messages": [{"ts": "1"}, {"ts": "0"}], "response_metadata": {"next_cursor": "unused"}},
    }

    def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
        return pages[str(params.get("cursor", ""))]

    rows = read_channel_history_or_refuse(get=get, channel="D1", token="test", limit=3)
    assert [row["ts"] for row in rows] == ["3", "2", "1"]
    assert all(row["channel"] == "D1" for row in rows)


@pytest.mark.parametrize(
    "page",
    [
        {"ok": True, "messages": [], "has_more": True},
        {"ok": True, "messages": [], "response_metadata": ["malformed"]},
        {"ok": True, "messages": [], "response_metadata": {"next_cursor": 7}},
        {"ok": True, "messages": "unreadable"},
        {"ok": True, "messages": [], "response_metadata": {"next_cursor": "same"}},
    ],
)
def test_unreadable_or_stalled_history_never_becomes_a_completed_count(page: RawAPIDict) -> None:
    def get(method: str, params: dict[str, str | int], *, token: str = "") -> RawAPIDict:
        return page

    with pytest.raises(ChannelReadRefusedError):
        read_channel_history_or_refuse(get=get, channel="D1", token="test")
