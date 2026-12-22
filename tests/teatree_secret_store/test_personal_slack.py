"""A person's own Slack token reads the link they hand over; with none, a refusal says what to do; disconnect ends it."""

from unittest.mock import patch

import httpx
import pytest
from django.test import Client, TestCase

from teatree.operators.operator_link import invite
from teatree.ops.models import Operator, UserSecret
from teatree.secret_store import pass_store
from teatree.secret_store.secret_registry import SLACK_USER_TOKENS, user_secret_id
from teatree.user_secrets import personal_slack
from teatree.user_secrets.personal_slack import PersonalSlackRefusalError, read_link

_LINK = "https://exampleteam.slack.com/archives/C0READABLE/p1700000000000100"
_HIDDEN = "https://exampleteam.slack.com/archives/C0HIDDEN00/p1700000000000100"
_NARROW = "https://exampleteam.slack.com/archives/C0NARROW00/p1700000000000100"


class _Slack:
    def __init__(self) -> None:
        self.tokens_used: list[str] = []

    def get(self, method: str, params: dict[str, str | int], *, token: str = "") -> dict[str, object]:
        self.tokens_used.append(token)
        channel = str(params.get("channel") or "")
        if channel == "C0HIDDEN00":
            return {"ok": False, "error": "channel_not_found"}
        if channel == "C0NARROW00":
            return {"ok": False, "error": "missing_scope", "needed": "groups:history"}
        if method == "users.info":
            return {"ok": True, "user": {"name": "cy"}}
        return {"ok": True, "messages": [{"ts": "1700000000.000100", "user": "U0CY", "text": "the invoice"}]}


class TestAPersonReadsWithTheirOwnSlackToken(TestCase):
    def setUp(self) -> None:
        self.slack = _Slack()
        self.store: dict[str, str] = {}
        self.enterContext(patch.object(personal_slack, "messaging_from_overlay", return_value=self.slack))
        self.enterContext(patch.object(pass_store, "pass_or_default", side_effect=self._read))
        self.alice = self.person("alice", holds="xoxp-alice-own")
        self.bob = self.person("bob", holds="xoxp-bob-own")

    def _read(self, entry: str, default: str = "") -> str:
        return self.store.get(entry, default)

    def person(self, handle: str, *, holds: str = "") -> Operator:
        operator = Operator.objects.create(gitlab_handle=handle, slack_id=f"U0{handle.upper()}")
        invite(handle)
        operator.refresh_from_db()
        if holds:
            self.store[SLACK_USER_TOKENS.instance(handle)] = holds
            UserSecret.objects.create(
                operator=operator, kind="slack", container_id=user_secret_id("slack", handle), fingerprint="0" * 12
            )
        return operator

    def test_the_link_is_read_with_the_asking_person_s_token_and_never_another_s(self) -> None:
        rows = read_link("gitlab:alice", _LINK)
        read_link("gitlab:bob", _LINK)

        assert rows[0]["text"] == "the invoice"
        assert set(self.slack.tokens_used[: len(self.slack.tokens_used) // 2]) == {"xoxp-alice-own"}
        assert set(self.slack.tokens_used[len(self.slack.tokens_used) // 2 :]) == {"xoxp-bob-own"}

    def test_a_person_with_no_connected_token_is_told_what_was_tried_and_where_to_connect_and_nothing_is_guessed(
        self,
    ) -> None:
        self.person("carol")

        with pytest.raises(PersonalSlackRefusalError) as refused:
            read_link("gitlab:carol", _LINK)

        text = str(refused.value)
        assert _LINK in text
        assert "carol's own Slack user token (none connected)" in text
        assert "no_personal_credential" in text
        assert personal_slack.setup_link() in text
        assert self.slack.tokens_used == []

    def test_a_caller_who_is_no_registered_person_is_refused_without_borrowing_anyone_s_token(self) -> None:
        for caller in ("local", "task:7", "gitlab:stranger", ""):
            with self.subTest(caller=caller), pytest.raises(PersonalSlackRefusalError, match="no_personal_credential"):
                read_link(caller, _LINK)
        assert self.slack.tokens_used == []

    def test_a_conversation_slack_hides_from_them_is_refused_in_slack_s_own_words(self) -> None:
        with pytest.raises(PersonalSlackRefusalError, match="channel_not_found") as hidden:
            read_link("gitlab:alice", _HIDDEN)
        with pytest.raises(PersonalSlackRefusalError, match="missing_scope") as narrow:
            read_link("gitlab:alice", _NARROW)

        assert "alice's own Slack user token (connected)" in str(hidden.value)
        assert "grant groups:history" in str(narrow.value)

    def test_disconnecting_revokes_the_token_at_slack_and_the_same_link_is_unreadable_again(self) -> None:
        revoked: list[str] = []

        def slack_api(request: httpx.Request) -> httpx.Response:
            revoked.append(request.headers["authorization"])
            return httpx.Response(200, json={"ok": True, "revoked": True})

        client = Client()
        client.force_login(self.alice.user)
        row = self.alice.user_secrets.get()
        with patch.object(
            personal_slack, "http_client", return_value=httpx.Client(transport=httpx.MockTransport(slack_api))
        ):
            client.post(f"/dash/me/secrets/{row.pk}/remove/")

        assert revoked == ["Bearer xoxp-alice-own"]
        with pytest.raises(PersonalSlackRefusalError, match="none connected"):
            read_link("gitlab:alice", _LINK)
        assert "xoxp-bob-own" not in revoked
