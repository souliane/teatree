"""A merge request of the factory repository that opens, reopens or turns ready is taken into review by its delivery.

The ingest entry point, the registry, the review decision, the dispatcher and the task persistence run for real on
stored sample payloads; only the code host is faked.
"""

from typing import Any

from django.test import override_settings

from teatree.core.backend_protocols import ReviewState
from teatree.core.models import ConfigSetting, IncomingEvent, Task, Ticket
from teatree.core.views._webhook_persistence import ingest
from teatree.loop.incoming_event_handling import handle_incoming_event
from teatree.loop.scanners.event_handler_types import HandlingOutcome
from teatree.loop.scanners.event_reactions import wired
from teatree.loop.scanners.reviewer_prs import ReviewerPrsScanner
from tests._declared_repos import declaring, entry
from tests.teatree_loop.scanners.event_reactions._merge_request_events import (
    MergeRequestEventCase,
    delivered,
    merge_request_webhook,
)
from tests.teatree_loop.scanners.test_gitlab_replay import FakeGitLabApi, replayer
from tests.teatree_loop.scanners.test_reviewer_prs_unrequested_repos import (
    BOT,
    OTHER_REPO,
    OWNER,
    REPO,
    FakeForge,
    _mr,
    _present_hours,
    poll,
)

REPLAYED_OPEN_MR: dict[str, Any] = {
    "iid": 1,
    "state": "opened",
    "created_at": "2026-11-25T10:00:00.000Z",
    "updated_at": "2026-11-25T10:00:00.000Z",
    "web_url": _mr(1)["web_url"],
    "sha": "a" * 40,
}


def webhook(iid: int, action: str = "open", *, repo: str = REPO) -> dict[str, Any]:
    payload = merge_request_webhook(action, iid=iid)
    payload["project"] = {"id": 101, "path_with_namespace": repo}
    payload["object_attributes"]["url"] = _mr(iid, repo=repo)["web_url"]
    return payload


@override_settings(FACTORY_HANDLE_EVENTS_IN_PROCESS=True)
class ReviewIntakeCase(MergeRequestEventCase):
    def setUp(self) -> None:
        super().setUp()
        self.row.delete()
        self.ticket.delete()
        ConfigSetting.objects.set_value("user_identity_aliases", [OWNER])
        self.enterContext(declaring([entry("reviewed-unasked", REPO, actions=["read", "review", "review_unasked"])]))
        self.forge = FakeForge()
        scanner = ReviewerPrsScanner(host=self.forge.host(), identities=(OWNER,), overlay_name="t3-teatree")
        previous = wired.register_deciders(ReviewerPrsScanner, lambda: [scanner])
        self.addCleanup(wired.register_deciders, ReviewerPrsScanner, previous)
        self.scanner = scanner
        self.enterContext(_present_hours(self.forge))

    def open_on_forge(self, *mrs: dict[str, Any]) -> None:
        self.forge.open_by_repo = {REPO: list(mrs)}

    @staticmethod
    def reviewing_urls() -> list[str]:
        return sorted(Task.objects.filter(phase="reviewing").values_list("ticket__issue_url", flat=True))


class TestAMergeRequestOpened(ReviewIntakeCase):
    def test_one_a_person_opened_with_no_reviewer_gets_a_reviewing_task_when_ingest_returns(self) -> None:
        self.open_on_forge(_mr(1))

        ingest(delivered(webhook(1)))

        assert self.reviewing_urls() == [_mr(1)["web_url"]]
        (row,) = IncomingEvent.objects.all()
        assert (row.origin, row.event_name, row.action, row.processed_at is not None) == (
            "relay",
            "merge_request",
            "open",
            True,
        )

    def test_one_naming_a_human_reviewer_and_not_the_factory_gets_one_too(self) -> None:
        self.open_on_forge(_mr(1, reviewers=("another-colleague",)))

        ingest(delivered(webhook(1)))

        assert self.reviewing_urls() == [_mr(1)["web_url"]]

    def test_the_delivery_and_a_poll_at_the_same_head_make_one_task(self) -> None:
        self.open_on_forge(_mr(1))

        ingest(delivered(webhook(1)))
        assert len(self.reviewing_urls()) == 1

        poll(self.scanner)

        assert len(self.reviewing_urls()) == 1

    def test_a_reopen_is_taken_in_like_an_open(self) -> None:
        self.open_on_forge(_mr(1))

        ingest(delivered(webhook(1, "reopen")))

        assert self.reviewing_urls() == [_mr(1)["web_url"]]


class TestAMergeRequestOnlyTheReplayHasSeen(ReviewIntakeCase):
    def test_the_stored_row_is_taken_into_review_when_the_worker_handles_it(self) -> None:
        self.open_on_forge(_mr(1))

        replay = replayer(FakeGitLabApi([REPLAYED_OPEN_MR]), REPO).replay_project(REPO)

        assert replay.new == 1
        assert self.reviewing_urls() == []
        (row,) = IncomingEvent.objects.all()
        assert handle_incoming_event(row) is HandlingOutcome.PROCESSED
        assert self.reviewing_urls() == [_mr(1)["web_url"]]


class TestAReviewTheDeliveryCouldNotMint(ReviewIntakeCase):
    def test_the_poll_mints_it_once_the_refusal_lifts_and_a_replay_of_the_same_change_does_not(self) -> None:
        self.open_on_forge(_mr(1))
        ConfigSetting.objects.set_value("review_auto_daily_cap", 0)
        ingest(delivered(webhook(1)))
        assert self.reviewing_urls() == []
        (row,) = IncomingEvent.objects.all()
        assert row.processed_at is not None

        ConfigSetting.objects.set_value("review_auto_daily_cap", 10)
        replay = replayer(FakeGitLabApi([REPLAYED_OPEN_MR]), REPO).replay_project(REPO)
        assert (replay.new, replay.duplicate) == (0, 1)
        assert self.reviewing_urls() == []

        poll(self.scanner)

        assert self.reviewing_urls() == [_mr(1)["web_url"]]


class TestTheReviewPoll(ReviewIntakeCase):
    def test_it_stores_a_merge_request_nobody_delivered_and_leaves_the_decision_to_the_intake(self) -> None:
        self.open_on_forge(_mr(1))

        assert self.scanner.scan() == []

        (row,) = IncomingEvent.objects.all()
        assert (row.origin, row.event_name, row.action, row.processed_at) == ("poll", "merge_request", "update", None)
        assert self.reviewing_urls() == []
        assert handle_incoming_event(row) is HandlingOutcome.PROCESSED
        assert self.reviewing_urls() == [_mr(1)["web_url"]]

    def test_it_stores_nothing_more_once_a_review_was_minted(self) -> None:
        self.open_on_forge(_mr(1))
        poll(self.scanner)
        assert self.reviewing_urls() == [_mr(1)["web_url"]]
        stored = IncomingEvent.objects.count()

        assert self.scanner.scan() == []

        assert IncomingEvent.objects.count() == stored

    def test_it_offers_a_refused_review_again_until_the_refusal_lifts(self) -> None:
        self.open_on_forge(_mr(1))
        ConfigSetting.objects.set_value("review_auto_daily_cap", 0)

        poll(self.scanner)
        poll(self.scanner)

        assert self.reviewing_urls() == []
        assert IncomingEvent.objects.filter(origin=IncomingEvent.Origin.POLL, processed_at__isnull=False).count() == 2

        ConfigSetting.objects.set_value("review_auto_daily_cap", 10)
        poll(self.scanner)

        assert self.reviewing_urls() == [_mr(1)["web_url"]]

    def test_it_keeps_a_dismissed_approval_for_itself_since_the_intake_cannot_read_it_again(self) -> None:
        self.open_on_forge(_mr(1))
        Ticket.objects.create(
            issue_url=_mr(1)["web_url"],
            role=Ticket.Role.REVIEWER,
            overlay="t3-teatree",
            extra={"reviewed_sha": "a" * 40, "last_review_state": ReviewState.APPROVED.value},
        )
        self.forge.review_state = ReviewState.DISMISSED

        signals = self.scanner.scan()

        assert [signal.kind for signal in signals] == ["reviewer_pr.approval_dismissed"]
        assert not IncomingEvent.objects.exists()

    def test_it_decides_a_merge_request_that_reports_no_update_time_itself(self) -> None:
        self.open_on_forge({key: value for key, value in _mr(1).items() if key != "updated_at"})

        signals = self.scanner.scan()

        assert [signal.kind for signal in signals] == ["reviewer_pr.unreviewed"]
        assert not IncomingEvent.objects.exists()

    def test_it_offers_a_pull_request_of_the_other_forge_to_intake_like_its_own(self) -> None:
        github_mr = {**_mr(1), "number": 1, "web_url": "https://github.com/team/project/pull/1"}
        self.open_on_forge(github_mr)

        with declaring(
            [entry("on-github", "team/project", forge="github", actions=["read", "review", "review_unasked"])]
        ):
            signals = self.scanner.scan()

        assert [signal.kind for signal in signals] == []
        assert list(IncomingEvent.objects.values_list("source", "origin")) == [("github", "poll")]


class TestAMergeRequestThatIsNotTaken(ReviewIntakeCase):
    def test_one_the_factory_or_its_owner_authored_gets_no_task(self) -> None:
        self.open_on_forge(_mr(1, author=BOT), _mr(2, author=OWNER))

        ingest(delivered(webhook(1)))
        ingest(delivered(webhook(2)))

        assert self.reviewing_urls() == []

    def test_a_draft_gets_none_until_the_update_that_marks_it_ready_and_then_one(self) -> None:
        self.open_on_forge(_mr(1, draft=True))
        ingest(delivered(webhook(1)))
        assert self.reviewing_urls() == []

        self.open_on_forge(_mr(1))
        ingest(delivered(webhook(1, "update")))

        assert self.reviewing_urls() == [_mr(1)["web_url"]]

    def test_one_of_a_repository_the_factory_does_not_review_unasked_gets_none(self) -> None:
        self.forge.open_by_repo = {OTHER_REPO: [_mr(1, repo=OTHER_REPO)]}

        ingest(delivered(webhook(1, repo=OTHER_REPO)))

        assert self.reviewing_urls() == []
        assert self.forge.listed_repos == []

    def test_a_delivery_that_names_no_address_for_its_merge_request_gets_none(self) -> None:
        self.open_on_forge(_mr(1))
        payload = webhook(1)
        del payload["object_attributes"]["url"]

        ingest(delivered(payload))

        assert self.reviewing_urls() == []

    def test_one_the_forge_no_longer_lists_as_open_gets_none(self) -> None:
        self.open_on_forge()

        ingest(delivered(webhook(1)))

        assert self.reviewing_urls() == []
