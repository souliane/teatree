import pytest
from django.test import TestCase

from teatree.forge_writes.bot_authored_repos import Authorship, factory_repo_authorship
from teatree.loop.scanners.base import ours_to_fix
from tests._source_activity_kit import factory_logins_declared

FACTORY = "example-group/tooling/example-factory"
BILLINGAPI = "example-group/tooling/billingapi"
BOT = "factory-bot"


@pytest.mark.parametrize("project", [FACTORY, BILLINGAPI])
@pytest.mark.parametrize(
    ("author", "authorship"),
    [
        (BOT, Authorship.FACTORY_AUTHORED),
        (BOT.upper(), Authorship.FACTORY_AUTHORED),
        ("the-owner", Authorship.HUMAN_AUTHORED),
        ("a-colleague", Authorship.HUMAN_AUTHORED),
        ("", Authorship.HUMAN_AUTHORED),
    ],
)
def test_a_factory_merge_request_is_the_factorys_only_when_a_declared_bot_wrote_it(
    project: str, author: str, authorship: Authorship
) -> None:
    assert factory_repo_authorship(project, author, (BOT,)) is authorship


def test_with_no_declared_bot_every_factory_merge_request_is_a_persons() -> None:
    assert factory_repo_authorship(FACTORY, BOT, ()) is Authorship.HUMAN_AUTHORED


@pytest.mark.parametrize("project", ["example-group/example-product", f"{FACTORY}-e2e", ""])
def test_a_repository_outside_the_two_factory_repositories_has_no_factory_authorship(project: str) -> None:
    assert factory_repo_authorship(project, BOT, (BOT,)) is None


class TestTheLoopLeavesAPersonsFactoryMergeRequestToThatPerson(TestCase):
    def setUp(self) -> None:
        self.enterContext(factory_logins_declared({"gitlab.com": [BOT]}))

    def test_a_persons_billingapi_merge_request_is_not_the_loops_to_fix(self) -> None:
        assert not ours_to_fix(f"https://gitlab.com/{BILLINGAPI}/-/merge_requests/12", "the-owner")

    def test_the_bots_factory_merge_request_and_a_persons_product_one_stay_the_loops(self) -> None:
        assert ours_to_fix(f"https://gitlab.com/{FACTORY}/-/merge_requests/12", BOT)
        assert ours_to_fix("https://gitlab.com/example-group/example-product/-/merge_requests/12", "the-owner")
