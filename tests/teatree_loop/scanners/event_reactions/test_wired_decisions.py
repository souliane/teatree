"""A push or an update of a merge request is judged by the scanner its loop wires, on the forge's live state.

The ingest entry point, the registry, the wired scanners, the dispatcher and the task persistence run for real on
stored sample payloads; only the code host is faked.
"""

from typing import Any
from unittest.mock import patch

from teatree.core.backend_protocols import MergeConflictState, PrMergeState, PrOpenState
from teatree.core.modelkit.review_origin import DIRECT, ORIGIN_KEY, OWN
from teatree.core.models import PullRequest, Task, Ticket
from teatree.loop.scanners.event_handler_types import HandlingOutcome
from teatree.loop.scanners.event_reactions import wired
from teatree.loop.scanners.mr_conflict import MrConflictJudge
from teatree.loop.scanners.reviewed_pr_head import ReviewedPrHeadJudge
from tests._declared_repos import declaring, entry
from tests._owner_aliases import register_owner_aliases
from tests.teatree_loop.scanners.event_reactions._merge_request_events import (
    IID,
    MR_URL,
    PROJECT,
    MergeRequestEventCase,
    delivered,
    merge_request_webhook,
)
from tests.teatree_loop.test_review_reopen_on_new_head import NEW_SHA, OLD_SHA, FakeCodeHost, _seed_reviewed_ticket
from tests.teatree_loop.test_scanners import FakeCodeHost as FakeConflictHost

SCOPE = ("https://gitlab.com/team/",)


def conflicted() -> PrMergeState:
    return PrMergeState(state="OPEN", merge_commit_oid="", conflict=MergeConflictState.CONFLICTED)


def clean() -> PrMergeState:
    return PrMergeState(state="OPEN", merge_commit_oid="", conflict=MergeConflictState.CLEAN)


def push_webhook() -> dict[str, Any]:
    return {
        "object_kind": "push",
        "user_username": "colleague",
        "project": {"id": 101, "path_with_namespace": PROJECT},
        "ref": "refs/heads/main",
    }


class WiredCase(MergeRequestEventCase):
    def wire(self, *scanners: object) -> None:
        for scanner in scanners:
            previous = wired.register_deciders(type(scanner), lambda scanner=scanner: [scanner])
            self.addCleanup(wired.register_deciders, type(scanner), previous)


class TestAConflictAfterAPushOrAnUpdate(WiredCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch("teatree.loop.fix_dispatch._live_head", return_value="a" * 40))
        self.enterContext(patch("teatree.loop.own_mr_fix_rounds.overlap_refusal", return_value=None))
        self.enterContext(patch("teatree.loop.persistence.merge_target_by_code", return_value=False))
        Ticket.objects.filter(pk=self.ticket.pk).update(state=Ticket.State.WORK_STARTED)
        self.host = FakeConflictHost(merge_state_by_pr={(PROJECT, IID): conflicted()})
        self.wire(MrConflictJudge(host=self.host, allowed_url_prefixes=SCOPE))

    def fix_tasks(self) -> list[Task]:
        return list(Task.objects.filter(execution_reason__contains=MR_URL))

    def test_an_update_of_our_merge_request_that_now_conflicts_starts_one_fix(self) -> None:
        assert self.deliver(delivered(merge_request_webhook("update"))) == [HandlingOutcome.PROCESSED]

        assert len(self.fix_tasks()) == 1
        assert self.host.fetch_pr_merge_state_calls == [(PROJECT, IID)]

    def test_a_push_to_the_project_reads_the_conflict_of_each_open_merge_request_of_ours_and_starts_the_same_fix(
        self,
    ) -> None:
        self.deliver(delivered(merge_request_webhook("update")))
        self.deliver(delivered(push_webhook()))

        assert len(self.fix_tasks()) == 1
        assert self.host.fetch_pr_merge_state_calls == [(PROJECT, IID)] * 2

    def test_a_merge_state_the_forge_has_not_computed_yet_keeps_the_delivery_to_read_again(self) -> None:
        self.host.merge_state_by_pr[PROJECT, IID] = PrMergeState(
            state="OPEN", merge_commit_oid="", conflict=MergeConflictState.UNKNOWN
        )

        assert self.deliver(delivered(merge_request_webhook("update"))) == [HandlingOutcome.RETRY]

        assert self.fix_tasks() == []

    def test_a_merge_request_the_forge_calls_clean_starts_nothing(self) -> None:
        self.host.merge_state_by_pr[PROJECT, IID] = clean()

        self.deliver(delivered(merge_request_webhook("update")))

        assert self.fix_tasks() == []

    def test_a_merge_request_that_is_not_ours_reads_nothing(self) -> None:
        self.deliver(delivered(merge_request_webhook("update", iid=99)))
        PullRequest.objects.all().delete()
        self.deliver(delivered(push_webhook()))

        assert self.host.fetch_pr_merge_state_calls == []

    def test_a_merge_request_the_forge_says_a_person_owns_is_not_judged_whatever_the_delivery_claims(self) -> None:
        self.host.ownership_by_pr[PROJECT, IID] = {"author": {"username": "a-person"}, "labels": []}
        claimed = merge_request_webhook("update")
        claimed["user"] = {"username": "the-factory"}

        with patch("teatree.loop.scanners.ownership.ours_to_fix", side_effect=lambda url, author: author != "a-person"):
            self.deliver(delivered(claimed))

        assert self.fix_tasks() == []

    def test_a_merge_request_of_another_box_is_not_judged(self) -> None:
        with patch("teatree.loop.scanners.ownership.owns_forge_item", return_value=False):
            self.deliver(delivered(merge_request_webhook("update")))

        assert self.fix_tasks() == []

    def test_a_delivery_that_claims_our_authorship_for_a_row_we_only_review_is_not_judged(self) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(role=Ticket.Role.REVIEWER)
        claimed = merge_request_webhook("update")
        claimed["user"] = {"username": "the-factory"}

        self.deliver(delivered(claimed))

        assert (self.fix_tasks(), self.host.fetch_pr_merge_state_calls) == ([], [])

    def test_a_forge_that_could_not_be_read_for_ownership_keeps_the_delivery_to_read_again(self) -> None:
        self.host.ownership_by_pr[PROJECT, IID] = {}

        assert self.deliver(delivered(merge_request_webhook("update"))) == [HandlingOutcome.RETRY]

        assert self.fix_tasks() == []

    def test_a_url_outside_the_scanners_scope_is_not_probed(self) -> None:
        self.wire(MrConflictJudge(host=self.host, allowed_url_prefixes=("https://elsewhere.example/",)))

        self.deliver(delivered(merge_request_webhook("update")))

        assert self.host.fetch_pr_merge_state_calls == []


class TestAMovedHeadOfAReviewedMergeRequest(WiredCase):
    def setUp(self) -> None:
        super().setUp()
        register_owner_aliases("owner")
        self.enterContext(declaring([entry("project", PROJECT)]))
        self.reviewed = _seed_reviewed_ticket(url="https://gitlab.com/team/project/-/merge_requests/8")
        Ticket.objects.filter(pk=self.reviewed.pk).update(overlay="t3-teatree")
        self.host = FakeCodeHost(live_head_by_url={self.reviewed.issue_url: NEW_SHA})
        self.wire(ReviewedPrHeadJudge(host=self.host, overlay_name="t3-teatree", allowed_url_prefixes=SCOPE))
        self.persisted = self.enterContext(patch("teatree.loop.incoming_event_handling.persist_agent_actions"))

    def review_requests(self) -> list[tuple[str, str, str]]:
        return [
            (action.zone, action.payload["head_sha"], action.payload["previous_sha"])
            for call in self.persisted.call_args_list
            for action in call.args[0]
            if action.zone == "t3:reviewer" and action.payload.get("trigger") == "reviewed_head_moved"
        ]

    def test_its_update_hands_the_review_the_poll_would_have_asked_for_to_the_reviewer(self) -> None:
        assert self.deliver(delivered(merge_request_webhook("update", iid=8))) == [HandlingOutcome.PROCESSED]

        assert self.review_requests() == [("t3:reviewer", NEW_SHA, OLD_SHA)]
        assert self.host.head_sha_calls == [(PROJECT, 8)]

    def test_an_update_that_leaves_the_head_where_the_review_was_asks_for_nothing(self) -> None:
        self.host.live_head_by_url[self.reviewed.issue_url] = OLD_SHA

        self.deliver(delivered(merge_request_webhook("update", iid=8)))

        assert self.review_requests() == []

    def test_an_unknown_open_state_keeps_the_delivery_for_retry(self) -> None:
        self.host.pr_open_state_default = PrOpenState.UNKNOWN
        assert self.deliver(delivered(merge_request_webhook("update", iid=8))) == [HandlingOutcome.RETRY]
        assert self.review_requests() == []

    def test_a_forge_that_names_no_head_keeps_the_delivery_to_read_again(self) -> None:
        self.host.live_head_by_url.clear()

        assert self.deliver(delivered(merge_request_webhook("update", iid=8))) == [HandlingOutcome.RETRY]
        assert self.review_requests() == []

    def test_a_merge_request_nobody_reviewed_reads_no_head(self) -> None:
        self.deliver(delivered(merge_request_webhook("update", iid=9)))

        assert self.host.head_sha_calls == []

    def test_a_push_to_our_own_merge_request_is_left_to_its_own_review_lane(self) -> None:
        self.reviewed.merge_extra(set_keys={ORIGIN_KEY: OWN})

        assert self.deliver(delivered(merge_request_webhook("update", iid=8))) == [HandlingOutcome.PROCESSED]

        assert self.review_requests() == []

    def test_a_reviewer_list_the_forge_cannot_read_keeps_the_delivery_to_read_again(self) -> None:
        self.reviewed.merge_extra(set_keys={ORIGIN_KEY: DIRECT})
        self.host.named = None

        assert self.deliver(delivered(merge_request_webhook("update", iid=8))) == [HandlingOutcome.RETRY]
        assert self.review_requests() == []
