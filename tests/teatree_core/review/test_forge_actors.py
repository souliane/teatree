from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.models import ConfigSetting
from teatree.core.review.forge_actors import ForgeActors, is_renovate_mr


@pytest.mark.parametrize(
    ("login", "user_type", "system", "expected"),
    [
        ("FACTORY-BOT", "", False, True),
        ("Project_42_BOT_A1", "", False, True),
        ("Dependabot[Bot]", "", False, True),
        ("worker", "Bot", False, True),
        ("", "", False, True),
        ("bob", "", True, True),
        ("bob", "User", False, False),
        ("chatbot_x", "", False, False),
    ],
)
def test_forge_actors_classifies_automation(*, login: str, user_type: str, system: bool, expected: bool) -> None:
    actors = ForgeActors(system_logins=frozenset({"factory-bot"}))
    assert actors.is_automation(login, user_type=user_type, system=system) is expected


def _mr(branch: str, login: str = "group_1_bot_abc", **author: object) -> dict[str, object]:
    return {"source_branch": branch, "author": {"username": login, **author}}


_RENOVATE_OR_NOT: dict[str, tuple[dict[str, object], bool]] = {
    "a configured bot login": (_mr("renovate/websocket-driver-0x-minor", bot=True), True),
    "a listed login in another case": (_mr("renovate/base-images", "Renovate-Bot-7", bot=True), True),
    "a listed token bot the forge does not flag": (_mr("renovate/base-images"), True),
    "the github shape": ({"headRefName": "renovate/x", "author": {"login": "group_1_bot_abc", "type": "Bot"}}, True),
    "a login that only starts with a listed one": (_mr("renovate/base-images", "Renovate-Bot-77", bot=True), False),
    "an unconfigured bot login": (_mr("renovate/base-images", "group_2_bot_def", bot=True), False),
    "a person on a renovate branch": (_mr("renovate/base-images", "Renovate-Bot-7"), False),
    "the prefix inside the branch": (_mr("factory/renovate/base-images", bot=True), False),
    "another branch of the bot": (_mr("fix/the-price-table", bot=True), False),
    "no author": ({"source_branch": "renovate/base-images"}, False),
}


class TestARenovateMergeRequestIsAConfiguredBotLoginOnARenovateBranch(TestCase):
    def test_each_shape_is_told_apart(self) -> None:
        ConfigSetting.objects.set_value("renovate_author_logins", ["group_1_bot_abc", "renovate-bot-7", " "])

        for case, (pr, expected) in _RENOVATE_OR_NOT.items():
            with self.subTest(case=case):
                assert is_renovate_mr(pr) is expected

    def test_no_merge_request_is_renovates_while_no_login_is_configured(self) -> None:
        for case, (pr, _expected) in _RENOVATE_OR_NOT.items():
            with self.subTest(case=case):
                assert is_renovate_mr(pr) is False

    def test_a_configured_login_that_is_one_of_the_factorys_own_is_never_renovates(self) -> None:
        ConfigSetting.objects.set_value("renovate_author_logins", ["factory-bot"])
        own = {
            **_mr("renovate/base-images", "factory-bot", bot=True),
            "web_url": "https://gitlab.com/a/b/-/merge_requests/1",
        }

        assert is_renovate_mr(own) is True
        with patch("teatree.core.review.forge_actors.declared_identities_for_url", return_value=("Factory-Bot",)):
            assert is_renovate_mr(own) is False
