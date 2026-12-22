from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import cast
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.modelkit.review_origin import DIRECT, MANUAL, ORIGIN_KEY
from teatree.core.models import ReviewAssignment, Ticket
from teatree.core.review.unasked_review import named_reviewers, no_longer_reviewing
from teatree.loop.scanners.reviewed_pr_head import ReviewedPrHeadJudge
from tests._declared_repos import declaring, entry
from tests._owner_aliases import register_owner_aliases
from tests.teatree_loop.test_review_reopen_on_new_head import FakeCodeHost

URL = "https://gitlab.example.com/team/factory/-/merge_requests/7"
FACTORY_BOT = "factory-bot"
REVIEWED, PUSHED = "a" * 40, "b" * 40


@dataclass
class _Forge:
    named: tuple[str, ...] | None

    def current_user(self) -> str:
        return "factory-account"

    def get_pr_author(self, *, pr_url: str) -> str:
        _ = pr_url
        return "a-colleague"

    def get_pr_review_request_logins(self, *, pr_url: str, by_hand: bool = False) -> tuple[str, ...] | None:
        _ = pr_url, by_hand
        return self.named

    def host(self) -> CodeHostBackend:
        return cast("CodeHostBackend", self)


def _reviewed_unasked(*slugs: str) -> AbstractContextManager[None]:
    return declaring(
        entry(slug.rpartition("/")[2], slug, actions=["read", "review", "review_unasked"]) for slug in slugs
    )


def _reviewer(*, state: str = Ticket.State.NOT_STARTED, origin: str = "") -> Ticket:
    ticket = Ticket.objects.create(
        overlay="acme", issue_url=URL, role=Ticket.Role.REVIEWER, extra={ORIGIN_KEY: origin} if origin else {}
    )
    Ticket.objects.filter(pk=ticket.pk).update(state=state)
    ticket.refresh_from_db()
    return ticket


def _new_head_judged(ticket: Ticket, *named: str) -> bool:
    Ticket.objects.filter(pk=ticket.pk).update(extra={**ticket.extra, "reviewed_sha": REVIEWED})
    ticket.refresh_from_db()
    host = FakeCodeHost(author="a-colleague", live_head_by_url={URL: PUSHED}, named=named)
    return ReviewedPrHeadJudge(host=host, overlay_name="acme").judge(ticket) is not None


_REPO = ("team/factory",)
_CASES = {
    "colleague": (("another-colleague",), _REPO, True),
    "colleague-assigned-too": (("another-colleague", "second-colleague"), _REPO, True),
    "colleague-and-us": (("another-colleague", "factory-account"), _REPO, False),
    "us-with-stray-blanks": ((" Factory-Account ",), _REPO, False),
    "an-alias-of-the-admin": (("the-owner",), _REPO, False),
    "the-declared-factory-bot": ((FACTORY_BOT,), _REPO, False),
    "third-party-bot-only": (("project_7_bot",), _REPO, True),
    "third-party-bot-and-colleague": (("project_7_bot", "another-colleague"), _REPO, True),
    "author-only": (("a-colleague",), _REPO, True),
    "nobody": ((), _REPO, True),
    "repo-not-listed": (("another-colleague",), (), False),
}


class TestANewHeadIsReviewedAgainOnlyWhenWeAreNamed(TestCase):
    def setUp(self) -> None:
        register_owner_aliases(*["The-Owner"])
        self.enterContext(
            patch("teatree.core.self_forge_identities.declared_identities_for_url", return_value=(FACTORY_BOT,))
        )
        self.enterContext(
            patch("teatree.core.review.forge_actors.declared_identities_for_url", return_value=(FACTORY_BOT,))
        )

    def test_a_merge_request_names_us_someone_else_or_nobody_one_way_for_every_reader(self) -> None:
        ticket = _reviewer(state=Ticket.State.REVIEW_DELIVERED)
        for case, (named, slugs, once) in _CASES.items():
            with self.subTest(case), _reviewed_unasked(*slugs):
                found = named_reviewers(URL, _Forge(named).host(), "acme")

                assert no_longer_reviewing(ticket, _Forge(named).host()) is once
                assert found is None or not found.unreadable

    def test_an_unasked_review_that_never_delivered_is_still_owed_a_new_head(self) -> None:
        with _reviewed_unasked(*_REPO):
            assert no_longer_reviewing(_reviewer(), _Forge(("another-colleague",)).host()) is False

    def test_a_reviewer_list_the_forge_cannot_read_is_never_read_as_the_end(self) -> None:
        ticket = _reviewer(state=Ticket.State.REVIEW_DELIVERED)
        with (
            _reviewed_unasked(*_REPO),
            pytest.raises(Exception, match="did not say who reviews"),
        ):
            no_longer_reviewing(ticket, _Forge(None).host())


class TestAReviewAskedByHandOrHandedOverEndsOnlyWithTheMergeRequest(TestCase):
    def setUp(self) -> None:
        register_owner_aliases("the-owner")
        self.enterContext(_reviewed_unasked(*_REPO))

    def test_one_asked_by_hand_goes_on_in_a_repository_reviewed_unasked_whoever_the_forge_names(self) -> None:
        ticket = _reviewer(state=Ticket.State.REVIEW_DELIVERED, origin=MANUAL)

        assert _new_head_judged(ticket, "another-colleague")

    def test_one_handed_over_in_a_channel_goes_on_in_a_repository_reviewed_unasked_whoever_the_forge_names(
        self,
    ) -> None:
        ticket = _reviewer(state=Ticket.State.REVIEW_DELIVERED, origin=DIRECT)
        ReviewAssignment.objects.create(mr_url=URL, user_id="U_OWNER", trigger=ReviewAssignment.Trigger.ASSIGNED)

        assert _new_head_judged(ticket, "another-colleague")


class TestAReviewTheForgeAskedForEndsWhenTheForgeNoLongerNamesUs(TestCase):
    def setUp(self) -> None:
        register_owner_aliases("the-owner")
        self.enterContext(_reviewed_unasked())
        self.ticket = _reviewer(state=Ticket.State.REVIEW_DELIVERED, origin=DIRECT)

    def test_it_goes_on_while_the_forge_names_us(self) -> None:
        assert no_longer_reviewing(self.ticket, _Forge(("the-owner",)).host()) is False

    def test_it_ends_once_we_are_removed(self) -> None:
        assert no_longer_reviewing(self.ticket, _Forge(("another-colleague",)).host()) is True
        assert not _new_head_judged(self.ticket, "another-colleague")

    def test_a_review_handed_over_in_a_channel_names_nobody_on_the_forge_and_goes_on(self) -> None:
        ReviewAssignment.objects.create(mr_url=URL, user_id="U_OWNER", trigger=ReviewAssignment.Trigger.ASSIGNED)

        assert _new_head_judged(self.ticket)
