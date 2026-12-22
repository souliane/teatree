# test-path: cross-cutting — the keystone, the GitHub merge write and the write guard for a queued branch.
"""A pull request whose base branch merges through a queue joins it at the gated head once and reports its standing.

The factory's own entry leaves the queue when its title or description changed after the join; one it could not
identify holds the pull request.
"""

from unittest.mock import Mock, patch

import httpx
import pytest
from django.utils import timezone

from teatree.backends.github import GitHubCodeHost
from teatree.backends.github.merge_queue import QueueStanding
from teatree.backends.github.merge_reads import MERGE_REFUSED
from teatree.core.backend_protocols import PrMessage
from teatree.core.factory.report import ReportKind
from teatree.core.merge import merge_ticket_pr
from teatree.core.merge.errors import MergePreconditionError, MergeTrainJoinedError
from teatree.core.merge.execution import execute_bound_merge
from teatree.core.merge.train_scan import FactoryJoin, factory_join, record_factory_join
from teatree.core.models import PullRequest, Ticket
from teatree.core.models.known_issue import KnownIssue
from teatree.core.pr_message import TEXT_CHANGED_SINCE_SCAN
from teatree.forge_writes.guard import ForgeWriteRefusedError
from teatree.loop.scanners.pr_sweep import PrSweepScanner
from teatree.loop.scanners.pr_sweep_types import PrSummary
from teatree.seam_default.merge_request_facet import MergeRequestHooks
from teatree.seam_default.overlay import DefaultOverlay
from teatree.utils.pr_ref import PrRef
from tests._github_api_fake import TOKEN
from tests._scoped_sleep import sleep_recorded
from tests.teatree_forge_writes import test_personal_merge_rule_github as personal_merge
from tests.teatree_forge_writes.test_personal_merge_rule_github import (
    HEAD,
    NODE,
    PR_ID,
    PR_URL,
    SLUG,
    _PersonalGitHubInstance,
    queue_standing,
)

ENTRY = {"id": "MQE_example1", "state": "QUEUED", "position": 1}
TITLE = "docs: smoke run"


class _QueuedBranch(_PersonalGitHubInstance):
    def setUp(self) -> None:
        super().setUp()
        self.queued = True
        self.entry: dict[str, object] | None = None
        self.removed: dict[str, object] | None = None
        self.standing_answer: object = None
        self.joins: list[dict[str, object]] = []
        self.leaves: list[dict[str, object]] = []
        self.query.pr_message = lambda: PrMessage(title=TITLE, body="")
        self.query.pr_web_url = lambda: PR_URL
        self.order()

    def _graphql(self, query: str, variables: dict[str, object]) -> object:
        if "dequeuePullRequest" in query:
            self.leaves.append(variables)
            self.entry = None
            return {"data": {"dequeuePullRequest": {"mergeQueueEntry": ENTRY}}}
        if "enqueuePullRequest" in query:
            self.joins.append(variables)
            self.entry = dict(ENTRY)
            return {"data": {"enqueuePullRequest": {"mergeQueueEntry": ENTRY}}}
        if "isMergeQueueEnabled" in query:
            return self.standing_answer or queue_standing(queued=self.queued, entry=self.entry, removed=self.removed)
        return super()._graphql(query, variables)

    def held(self, *, saying: str) -> None:
        with pytest.raises(MergePreconditionError, match=saying) as refused:
            self.merge()
        assert not isinstance(refused.value, MergeTrainJoinedError)
        assert (self.joins, self.merge_sent()) == ([], [])


class TestAQueuedBranchAdmitsThePullRequestAtTheGatedHead(_QueuedBranch):
    def test_it_joins_the_queue_bound_to_the_head_and_sends_no_direct_merge(self) -> None:
        with pytest.raises(MergeTrainJoinedError):
            self.merge()

        assert self.joins == [{"pullRequestId": NODE, "expectedHeadOid": HEAD}]
        assert self.merge_sent() == []

    def test_a_branch_without_a_queue_still_merges_directly(self) -> None:
        self.queued = False

        self.merge()

        assert (self.joins, len(self.merge_sent())) == ([], 1)

    def test_a_title_or_description_edited_after_the_scan_does_not_join(self) -> None:
        self.query.pr_message = lambda: PrMessage(title=TITLE, body="A body the scan passed.")

        self.held(saying="changed after the merge-message scan")


class TestTheQueueStandingDecidesAnotherAdmission(_QueuedBranch):
    def test_a_pull_request_already_in_the_queue_is_not_enqueued_again(self) -> None:
        self.entry = dict(ENTRY)

        with pytest.raises(MergeTrainJoinedError):
            self.merge()

        assert (self.joins, self.merge_sent()) == ([], [])

    def test_an_entry_the_queue_cannot_merge_is_reported_and_not_enqueued_again(self) -> None:
        self.entry = {**ENTRY, "state": "UNMERGEABLE"}

        self.held(saying="cannot merge its entry")

    def test_one_the_queue_removed_at_this_head_waits_for_a_new_head(self) -> None:
        self.removed = {"reason": "the checks of its merge group failed", "beforeCommit": {"oid": HEAD}}

        self.held(saying="left the merge queue at this head.*the checks of its merge group failed")

    def test_one_removed_at_an_older_head_joins_again_at_the_new_one(self) -> None:
        self.removed = {"reason": "the checks of its merge group failed", "beforeCommit": {"oid": "0" * 40}}

        with pytest.raises(MergeTrainJoinedError):
            self.merge()

        assert self.joins == [{"pullRequestId": NODE, "expectedHeadOid": HEAD}]

    def test_a_standing_that_cannot_be_read_neither_joins_nor_merges(self) -> None:
        unreadable = (
            {"errors": [{"message": "Something went wrong"}]},
            {"data": {"repository": {"pullRequest": {"id": NODE, "headRefOid": HEAD}}}},
        )
        for answer in unreadable:
            with self.subTest(answer=answer):
                self.standing_answer = answer
                self.held(saying="merge queue standing")

    def test_a_head_that_moved_since_the_gate_does_not_join(self) -> None:
        self.standing_answer = queue_standing(queued=True, head="f" * 40)

        self.held(saying="head")


class TestOnlyTheGatedJoinLeavesTheGuard(_QueuedBranch):
    def test_a_join_sent_outside_the_keystone_is_refused_before_any_request(self) -> None:
        self._serve()

        result = GitHubCodeHost(token=TOKEN).merge_pr_squash_bound(
            slug=SLUG, pr_id=PR_ID, expected_head_oid=HEAD, message=PrMessage(title=TITLE, body="")
        )

        assert (result.returncode, MERGE_REFUSED in result.stderr, self.joins) == (4, True, [])

    def test_a_join_naming_another_pull_request_than_the_gated_one_is_refused(self) -> None:
        self._serve()
        self.github.rest[f"GET /repos/{SLUG}/pulls/{PR_ID}"] = httpx.Response(
            200,
            json={
                "number": PR_ID,
                "node_id": "PR_another",
                "html_url": PR_URL,
                "state": "open",
                "head": {"sha": HEAD, "ref": "dev/smoke"},
                "base": {"ref": "main"},
                "title": TITLE,
                "body": "",
            },
        )

        with pytest.raises(ForgeWriteRefusedError, match="not a routed mutation"):
            execute_bound_merge(ref=self.query.ref, expected_head_oid=HEAD, query=self.query)

        assert self.joins == []


class TestTheTicketMergeStepRecordsItsOwnQueueEntry(_QueuedBranch):
    _cleared = personal_merge.TestTheSmokePullRequestLandsThroughItsTicketMergeStep._cleared

    def test_the_clear_stays_live_and_the_join_is_recorded_with_its_entry(self) -> None:
        clear = self._cleared()
        self._serve()

        with (
            patch("teatree.core.merge.train_scan.registered_overlays", return_value=[DefaultOverlay()]),
            pytest.raises(MergeTrainJoinedError),
        ):
            merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")

        clear.refresh_from_db()
        joined = factory_join(PrRef(SLUG, PR_ID, "github"))
        assert (clear.consumed_at, clear.ticket.state) == (None, Ticket.State.REVIEW_REQUESTED)
        assert joined is not None
        assert (joined.head, joined.car) == (HEAD, ENTRY["id"])

    def test_the_train_car_hook_names_the_queue_entry_of_a_github_pull_request(self) -> None:
        self.entry = dict(ENTRY)

        assert MergeRequestHooks.train_car(PR_URL) == ENTRY["id"]


class TestTheFactorysOwnEntryLeavesTheQueueWhenItsTextChanged(_QueuedBranch):
    def setUp(self) -> None:
        super().setUp()
        self._serve()
        ticket = Ticket.objects.create(overlay="t3-teatree")
        PullRequest.objects.create(ticket=ticket, overlay=ticket.overlay, url=PR_URL, repo=SLUG, iid=str(PR_ID))
        self.notices = self.enterContext(patch("teatree.core.notify.notify_user_outcome"))

    def joined(self, text: str, *, car: str = str(ENTRY["id"])) -> None:
        self.entry = {**ENTRY, "id": car}
        with patch("teatree.core.merge.train_scan.registered_overlays", return_value=[DefaultOverlay()]):
            record_factory_join(PrRef(SLUG, PR_ID, "github"), HEAD, text, url=PR_URL, riding_before="")
        self.entry = dict(ENTRY)

    def swept(self, *, changes_requested: bool = False) -> tuple[str, Mock]:
        pr = PrSummary(
            slug=SLUG,
            number=PR_ID,
            head_sha=HEAD,
            is_draft=False,
            has_changes_requested=changes_requested,
            url=PR_URL,
            host_kind="github",
        )
        keystone = Mock()
        sweep = PrSweepScanner(
            repos=(SLUG,), api=Mock(list_open_prs=Mock(return_value=[pr])), keystone=keystone, notifier=Mock()
        )
        attempt = sweep.evaluate_one(slug=SLUG, pr_id=PR_ID)
        assert attempt is not None
        return attempt.reason, keystone

    def test_an_edited_text_takes_the_factorys_entry_off_before_any_other_gate_reads_the_pull_request(self) -> None:
        self.joined(PrMessage(title=TITLE, body="The description the scan passed.").as_text())

        reason, keystone = self.swept(changes_requested=True)

        assert TEXT_CHANGED_SINCE_SCAN in reason
        assert self.leaves == [{"pullRequestId": NODE}]
        keystone.merge_clear.assert_not_called()

    def test_the_text_the_scan_passed_keeps_the_entry_on_the_queue(self) -> None:
        self.joined(PrMessage(title=TITLE, body="").as_text())

        reason, _ = self.swept(changes_requested=True)

        assert (reason, self.leaves) == ("changes_requested", [])

    def test_an_entry_the_factory_did_not_create_stays_and_the_owner_is_told(self) -> None:
        self.joined(PrMessage(title=TITLE, body="The description the scan passed.").as_text(), car="MQE_another")

        reason, _ = self.swept(changes_requested=True)

        assert (reason, self.leaves) == ("changes_requested", [])
        self.notices.assert_called_once()
        assert self.notices.call_args.kwargs["idempotency_key"] == f"train-car-left-riding:{PR_URL}@{HEAD}"

    def test_an_entry_the_factory_could_not_identify_holds_the_pull_request_and_none_is_taken_off(self) -> None:
        scanned, edited = (PrMessage(title=TITLE, body=body).as_text() for body in ("", "Edited after the join."))
        for case, (text, notices) in {"its text unchanged": (scanned, 0), "its text changed": (edited, 1)}.items():
            with self.subTest(case=case):
                self.notices.reset_mock()
                with sleep_recorded():
                    self.joined(text, car="")
                KnownIssue.objects.update(resolved_at=timezone.now())

                reason, keystone = self.swept(changes_requested=True)

                assert "could not identify its own car" in reason
                assert self.leaves == []
                keystone.merge_clear.assert_not_called()
                assert self.notices.call_count == notices
                [row] = KnownIssue.objects.open().filter(kind=ReportKind.OWN_TRAIN_CAR_UNKNOWN)
                assert PR_URL in row.summary

    def test_a_leave_sent_outside_the_factorys_own_car_check_is_refused_before_any_request(self) -> None:
        self.entry = dict(ENTRY)
        standing = QueueStanding.read(SLUG, PR_ID, token=TOKEN)
        assert standing is not None

        with pytest.raises(ForgeWriteRefusedError, match="not a routed mutation"):
            standing.leave_queue(token=TOKEN)

        assert self.leaves == []


class TestOnlyTheEntryTheFactoryCreatedIsItsOwn(_QueuedBranch):
    _cleared = personal_merge.TestTheSmokePullRequestLandsThroughItsTicketMergeStep._cleared
    swept = TestTheFactorysOwnEntryLeavesTheQueueWhenItsTextChanged.swept

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch("teatree.core.notify.notify_user_outcome"))
        self.enterContext(patch("teatree.core.merge.train_scan.registered_overlays", return_value=[DefaultOverlay()]))

    def merged_then_edited(self) -> tuple[FactoryJoin | None, str]:
        clear = self._cleared()
        self._serve()
        with pytest.raises(MergeTrainJoinedError):
            merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")
        joined = factory_join(PrRef(SLUG, PR_ID, "github"))
        edited = {"number": PR_ID, "node_id": NODE, "html_url": PR_URL, "state": "open", "draft": False}
        self.github.answer("GET", personal_merge._PULL, {**edited, "title": TITLE, "body": "Edited after the join."})
        reason, _ = self.swept(changes_requested=True)
        return joined, reason

    def test_a_persons_entry_already_on_the_queue_is_never_recorded_and_never_taken_off(self) -> None:
        self.entry = {**ENTRY, "id": "MQE_a_person"}

        joined, reason = self.merged_then_edited()

        assert (joined, self.joins, self.leaves, reason) == (None, [], [], "changes_requested")

    def test_the_entry_the_factory_created_is_recorded_and_taken_off_once_its_text_changed(self) -> None:
        joined, reason = self.merged_then_edited()

        assert joined is not None
        assert (joined.car, self.leaves) == (ENTRY["id"], [{"pullRequestId": NODE}])
        assert TEXT_CHANGED_SINCE_SCAN in reason
