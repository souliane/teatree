"""A person's own Notion token reads the table they name; with none, or without access, the refusal says what to do."""

from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.backends.notion.errors import NotionError
from teatree.operators.operator_link import invite
from teatree.ops.models import Operator, UserSecret
from teatree.secret_store import pass_store
from teatree.secret_store.secret_registry import NOTION_USER_TOKENS, user_secret_id
from teatree.user_secrets import personal_notion
from teatree.user_secrets.personal_notion import PersonalNotionRefusalError, read_rows

_TABLE = "https://www.notion.so/example/0123456789abcdef0123456789abcdef"


class _Rows:
    def __init__(self, tokens: list[str], *, refuse: bool = False) -> None:
        self.tokens, self.refuse = tokens, refuse

    def __call__(self, client: object) -> "_Rows":
        self.tokens.append(client.token)  # ty: ignore[unresolved-attribute]
        return self

    def run(self, source: str, **_: object) -> dict[str, object]:
        if self.refuse:
            msg = "object_not_found: the table is not shared with the integration"
            raise NotionError(msg)
        return {"source": source, "count": 1, "rows": [{"Name": "Offer"}]}


class TestAPersonReadsATableWithTheirOwnNotionToken(TestCase):
    def setUp(self) -> None:
        self.store: dict[str, str] = {}
        self.tokens: list[str] = []
        self.enterContext(patch.object(pass_store, "pass_or_default", side_effect=lambda e, d="": self.store.get(e, d)))
        self.alice = self.person("alice", holds="ntn-alice-own")
        self.person("bob", holds="ntn-bob-own")

    def person(self, handle: str, *, holds: str = "") -> Operator:
        operator = Operator.objects.create(gitlab_handle=handle, slack_id=f"U0{handle.upper()}")
        invite(handle)
        operator.refresh_from_db()
        if holds:
            self.store[NOTION_USER_TOKENS.instance(handle)] = holds
            UserSecret.objects.create(
                operator=operator, kind="notion", container_id=user_secret_id("notion", handle), fingerprint="0" * 12
            )
        return operator

    def read(self, person: str, *, refuse: bool = False) -> dict[str, object]:
        with patch.object(personal_notion, "RowQuery", _Rows(self.tokens, refuse=refuse)):
            return read_rows(person, _TABLE)

    def test_the_table_is_read_with_the_asking_person_s_token_and_never_another_s(self) -> None:
        assert self.read("gitlab:alice")["count"] == 1
        self.read("gitlab:bob")

        assert self.tokens == ["ntn-alice-own", "ntn-bob-own"]

    def test_a_person_who_plugged_none_and_one_who_is_not_registered_are_refused_and_nothing_is_borrowed(self) -> None:
        self.person("carol")

        for caller, expected in (("gitlab:carol", "none plugged"), ("local", "not an active registered person")):
            with (
                self.subTest(caller=caller),
                pytest.raises(PersonalNotionRefusalError, match="no_personal_credential") as e,
            ):
                self.read(caller)
            assert expected in str(e.value)
            assert personal_notion.setup_link() in str(e.value)
        assert self.tokens == []

    def test_a_table_not_shared_with_their_integration_is_refused_in_notion_s_own_words(self) -> None:
        with pytest.raises(PersonalNotionRefusalError, match="object_not_found") as refused:
            self.read("gitlab:alice", refuse=True)

        assert "alice's own Notion integration token (plugged)" in str(refused.value)
        assert _TABLE in str(refused.value)

    def test_the_instance_writes_with_its_admin_s_own_token_and_no_one_else_s(self) -> None:
        nobody = personal_notion.own_notion_token()
        Operator.objects.filter(gitlab_handle="bob").update(role="admin")

        assert (nobody, personal_notion.own_notion_token()) == ("", "ntn-bob-own")

    def test_a_removed_token_is_no_longer_read(self) -> None:
        self.alice.user_secrets.get().remove()

        with pytest.raises(PersonalNotionRefusalError, match="none plugged"):
            self.read("gitlab:alice")
