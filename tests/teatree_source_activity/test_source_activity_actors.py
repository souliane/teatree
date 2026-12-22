import pytest
from django.test import TestCase

from teatree.source_activity.actors import ForgeActors, is_bot_account, username
from tests._source_activity_kit import declare_factory_logins

_FORGE = "https://gitlab.com/example-group/tooling/billingapi/-/merge_requests/97"


@pytest.mark.parametrize(
    ("login", "bot"),
    [
        ("ExampleCodeReviewBot", True),
        ("factory-bot", True),
        ("renovatebot", True),
        ("project_278964_bot_3f1c2a", True),
        ("bot-release-notes", True),
        ("abbott", False),
        ("botond", False),
        ("robotics-lead", False),
        ("a-colleague", False),
        ("", False),
    ],
)
def test_a_login_is_a_bot_only_where_bot_ends_it_or_stands_as_its_own_word(login: str, *, bot: bool) -> None:
    assert is_bot_account({"username": login}) is bot


def test_a_user_the_forge_flags_as_a_bot_is_one_whatever_its_login() -> None:
    assert is_bot_account({"username": "svc-reviewer", "bot": True}) is True
    assert is_bot_account({"username": "svc-reviewer", "bot": "yes"}) is False


@pytest.mark.parametrize(
    ("user", "login"),
    [
        ({"username": "a-colleague"}, "a-colleague"),
        ("a-colleague", "a-colleague"),
        ({}, ""),
        (None, ""),
        ({"id": 3}, ""),
    ],
)
def test_a_login_reads_from_a_user_object_or_a_plain_string(user: object, login: str) -> None:
    assert username(user) == login


_ACTORS = ForgeActors.of(["The-Owner", "Factory-Agent"])
_FACTORY = ForgeActors(selves=frozenset({"the-owner", "factory-agent"}), factory=frozenset({"factory-agent"}))


@pytest.mark.parametrize(
    ("user", "automation"),
    [
        ({"username": "FACTORY-AGENT"}, True),
        ({"username": "factory-bot"}, True),
        ({"username": "project_9_bot_ab12"}, True),
        ({"username": "svc-reviewer", "bot": True}, True),
        ({"username": ""}, True),
        (None, True),
        ({"username": "the-owner"}, False),
        ({"username": "a-colleague"}, False),
    ],
)
def test_automation_is_a_declared_factory_login_a_bot_or_nobody_we_can_name(user: object, *, automation: bool) -> None:
    assert _FACTORY.is_automation(user) is automation


def test_the_owner_is_ours_but_never_automation() -> None:
    assert _FACTORY.is_self({"username": "THE-OWNER"}) is True
    assert _FACTORY.is_automation({"username": "THE-OWNER"}) is False


@pytest.mark.parametrize(
    ("user", "login"),
    [
        ({"username": "A-Colleague"}, "A-Colleague"),
        ({"username": "the-owner"}, ""),
        ({"username": "THE-OWNER"}, ""),
        ({"username": "renovatebot"}, ""),
        ({"username": ""}, ""),
    ],
)
def test_a_colleague_is_a_named_login_that_is_neither_ours_nor_a_bot(user: object, login: str) -> None:
    assert _ACTORS.colleague_login(user) == login


class TestActorsForAForgeUrl(TestCase):
    def test_the_owner_aliases_and_the_logins_declared_for_the_host_are_ours_and_only_the_declared_are_factory(
        self,
    ) -> None:
        declare_factory_logins(self, {"gitlab.com": ["Factory-Agent"], "git.example.com": ["elsewhere"]})

        actors = ForgeActors.for_url(_FORGE, owners=["The-Owner"])

        assert actors.selves == {"the-owner", "factory-agent"}
        assert actors.factory == {"factory-agent"}

    def test_a_host_declaring_nothing_leaves_only_the_owner_aliases(self) -> None:
        declare_factory_logins(self, {})

        actors = ForgeActors.for_url(_FORGE, owners=["the-owner"])

        assert actors.selves == {"the-owner"}
        assert actors.factory == frozenset()
