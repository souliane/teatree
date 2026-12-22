"""The owner's merge request the ship did not open is the factory's own work: one author ticket on its branch.

Each test runs the loop's own tick: the open-merge-request scan, then ``act_phase``. A take that may not happen
changes no row, and says why once per merge request and head.
"""

import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from threading import Barrier, BrokenBarrierError
from typing import TypedDict, Unpack
from unittest.mock import patch

from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.core.intake.repo_expansion import provision_added_repos
from teatree.core.modelkit.task_failure_taxonomy import SUPERSEDED_PREFIX
from teatree.core.models import AutoReviewDispatch, CriticVerdict, PullRequest, Task, Ticket, Worktree
from teatree.deployment_mode import AUTO_TICKETS_SETTING, MODE_SETTING
from teatree.loop import own_mr_adoption
from teatree.loop.phases import act_phase
from teatree.loop.scanners.my_prs_ci import reset_ci_memo
from teatree.loop.tick import TickReport
from teatree.merge_gates.merge_rework import schedule_merge_rework
from teatree.task_queues import tasks_setting
from teatree.utils.throttled_log import reset_throttle
from tests._merge_chain_fixtures import record_plan
from tests._own_merge_request_scope import owners_listing, owners_merge_requests_in_scope
from tests.factories import ReviewVerdictFactory
from tests.teatree_loop.own_mr_ship_harness import (
    BOT,
    HEAD_FOUR,
    HEAD_ONE,
    HEAD_THREE,
    HEAD_TWO,
    MR_URL,
    OWNER,
    RED_FACTS,
    SLUG,
    Facts,
    Forge,
    merge_request,
    ship_scanner,
)

BRANCH = "owner/delivery-date-summary"
COLLEAGUE = "colleague-login"
TAKE_LOG = "teatree.loop.own_mr_adoption"


class _Listing(TypedDict, total=False):
    author: str
    sha: str
    branch: str
    forge: type[Forge]
    ci: str
    draft: bool
    live_head: str


class ListsEveryAuthor(Forge):
    """A listing that returns merge requests the owner did not write, as an assignee listing does."""

    def list_my_prs(
        self, *, author: str, updated_after: str | None = None, enrich: bool = True
    ) -> list[dict[str, object]]:
        _ = (author, updated_after, enrich)
        return self.open_merge_requests


@override_settings(TASKS=tasks_setting())
class _TakeCase(TestCase):
    owner_alias = True
    our_token_signs_in_as = BOT

    def setUp(self) -> None:
        reset_ci_memo()
        reset_throttle()
        self.addCleanup(reset_throttle)
        self.declared = self.enterContext(owners_merge_requests_in_scope(SLUG, owner_alias=self.owner_alias))
        self.enterContext(
            patch(
                "teatree.hooks.foreign_mr_cli.cold_reader.mapping_setting",
                return_value={"gitlab.com": [self.our_token_signs_in_as]},
            )
        )
        self.limit_dm = self.enterContext(patch("teatree.core.review.review_arming.notify_user"))

    def tick(self, **listing: Unpack[_Listing]) -> None:
        fields: dict[str, object] = {
            "source_branch": listing.get("branch", BRANCH),
            "draft": listing.get("draft", False),
        }
        listed = merge_request(
            author=listing.get("author", OWNER), sha=listing.get("sha", HEAD_ONE), merge_fields=fields
        )
        forge = listing.get("forge", Forge)([listed])
        ci = listing.get("ci", "success")
        scanner = ship_scanner(forge, verdict=lambda _url: ci, facts=Facts(RED_FACTS))
        if not self.owner_alias:
            scanner.identities = ()
        report = TickReport(started_at=timezone.now())
        report.signals.extend(scanner.scan())
        with (
            self.captureOnCommitCallbacks(execute=True),
            patch(
                "teatree.loop.fix_dispatch._live_head",
                return_value=listing.get("live_head", listing.get("sha", HEAD_ONE)),
            ),
        ):
            act_phase(report)

    @staticmethod
    def hold_at(head: str, *, ticket: Ticket | None = None) -> None:
        ReviewVerdictFactory(
            hold=True, ticket=ticket or Ticket.objects.get(issue_url=MR_URL), slug=SLUG, pr_id=7, reviewed_sha=head
        )

    @staticmethod
    def rounds() -> list[Task]:
        return list(Task.objects.filter(phase="debugging").order_by("pk"))

    @staticmethod
    def own_review_row(**fields: object) -> Ticket:
        return Ticket.objects.create(
            overlay="t3-teatree",
            issue_url=MR_URL,
            role=Ticket.Role.REVIEWER,
            state=fields.pop("state", Ticket.State.REVIEW_DELIVERED),
            **fields,
        )

    def assert_untaken_twice_said_once(self, reason: str, **listing: Unpack[_Listing]) -> None:
        with self.assertLogs(TAKE_LOG, level="INFO") as said:
            self.tick(**listing)
            self.tick(**listing)
        untaken = [line for line in said.output if "stays untaken" in line]
        assert len(untaken) == 1, said.output
        assert reason in untaken[0]
        assert not PullRequest.objects.filter(url=MR_URL).exists()
        assert self.rounds() == []


class TestTheOwnersMergeRequestIsTakenAsAnAuthorTicket(_TakeCase):
    def test_it_becomes_an_author_ticket_on_its_source_branch_with_its_checkout_queued(self) -> None:
        self.tick()

        ticket = Ticket.objects.get(issue_url=MR_URL)
        assert (ticket.role, ticket.state, ticket.extra["branch"]) == (
            Ticket.Role.AUTHOR,
            Ticket.State.PR_OPENED,
            BRANCH,
        )
        assert PullRequest.objects.get(url=MR_URL).ticket_id == ticket.pk
        assert ticket.repos == [SLUG]
        queued = DBTaskResult.objects.filter(task_path=provision_added_repos.module_path)
        assert [row.args_kwargs["args"][0] for row in queued] == [ticket.pk]
        assert not ticket.tasks.exists()

    def test_the_row_of_its_own_review_becomes_that_ticket_without_the_marks_of_a_review(self) -> None:
        reviewed = self.own_review_row(
            extra={
                "self_pr_review_variant": "review",
                "review_origin": "own",
                "reviewed_sha": HEAD_ONE,
                "discharged_sha": HEAD_ONE,
            }
        )

        self.tick()

        (ticket,) = Ticket.objects.filter(issue_url=MR_URL)
        assert (ticket.pk, ticket.role, ticket.state) == (reviewed.pk, Ticket.Role.AUTHOR, Ticket.State.PR_OPENED)
        assert PullRequest.objects.get(url=MR_URL).ticket_id == reviewed.pk
        assert not {"self_pr_review_variant", "reviewed_sha", "discharged_sha"} & set(ticket.extra)
        assert ticket.extra["review_origin"] == "own"

    def test_a_draft_is_taken_too(self) -> None:
        self.tick(draft=True)

        assert Ticket.objects.get(issue_url=MR_URL).state == Ticket.State.PR_OPENED


@override_settings(TASKS=tasks_setting())
class TestConcurrentBranchTakes(TransactionTestCase):
    def test_only_one_request_takes_the_same_source_branch(self) -> None:
        raw = owners_listing(branch=BRANCH, head=HEAD_ONE)
        next_request = MR_URL.rsplit("/", 1)[0] + "/8"
        ready = Barrier(2)
        claiming = Barrier(2, timeout=4)
        take = own_mr_adoption._take

        def meet_after_the_claim_check(url: str, *, overlay: str, source: own_mr_adoption.MergeRequestSource) -> Ticket:
            with suppress(BrokenBarrierError):
                claiming.wait()
            return take(url, overlay=overlay, source=source)

        def reconcile(url: str) -> Ticket | None:
            try:
                ready.wait(timeout=10)
                return own_mr_adoption.take_our_merge_request(url, raw=raw, head=HEAD_ONE)
            finally:
                connections.close_all()

        with (
            owners_merge_requests_in_scope(SLUG),
            patch.object(own_mr_adoption, "_take", side_effect=meet_after_the_claim_check),
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            owners = list(workers.map(reconcile, (MR_URL, next_request), timeout=30))

        assert sum(owner is not None for owner in owners) == 1
        assert PullRequest.objects.filter(url__in=(MR_URL, next_request)).count() == 1


class TestARedPipelineIsFixedOnlyOnAMergeRequestATicketOwns(_TakeCase):
    def test_the_round_starts_on_the_taken_ticket_without_planning(self) -> None:
        self.tick(ci="failed")

        (round_task,) = self.rounds()
        assert round_task.ticket.state == Ticket.State.PR_OPENED
        assert not Task.objects.filter(phase="planning").exists()

    def test_a_red_bot_merge_request_no_ticket_owns_gets_no_ticket_and_no_round(self) -> None:
        self.tick(author=BOT, forge=ListsEveryAuthor, ci="failed")

        assert not Ticket.objects.filter(issue_url=MR_URL).exists()
        assert self.rounds() == []


class TestATakeThatMayNotHappenChangesNothingAndSaysWhyOnce(_TakeCase):
    def test_a_merge_request_the_factory_bot_wrote_is_left_to_its_own_ticket(self) -> None:
        self.assert_untaken_twice_said_once(
            "not the owner, so it is not taken as ours", author=BOT, forge=ListsEveryAuthor
        )

        assert not Ticket.objects.exists()

    def test_a_blank_author_is_not_taken(self) -> None:
        self.assert_untaken_twice_said_once("its author is unreadable", author="", forge=ListsEveryAuthor)

        assert not Ticket.objects.exists()

    def test_a_blank_branch_is_not_taken(self) -> None:
        self.assert_untaken_twice_said_once("its source branch is unreadable", branch="")

        assert not Ticket.objects.exists()

    def test_a_branch_a_live_ticket_records_as_its_own_is_not_taken(self) -> None:
        other = Ticket.objects.create(
            overlay="t3-teatree",
            issue_url="https://gitlab.com/acme/widgets/-/issues/3",
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.CODED,
            extra={"branch": BRANCH},
        )

        self.assert_untaken_twice_said_once(f"ticket {other.pk} already works on {BRANCH}")

        assert not Ticket.objects.filter(issue_url=MR_URL).exists()

    def test_the_same_branch_name_in_another_repository_or_on_a_finished_ticket_does_not_stop_the_take(self) -> None:
        for number, state, repo in ((3, Ticket.State.CODED, "acme/other"), (4, Ticket.State.RETRO_RECORDED, SLUG)):
            Ticket.objects.create(
                overlay="t3-teatree",
                issue_url=f"https://gitlab.com/acme/widgets/-/issues/{number}",
                role=Ticket.Role.AUTHOR,
                state=state,
                repos=[repo],
                extra={"branch": BRANCH},
            )

        self.tick()

        taken = Ticket.objects.get(issue_url=MR_URL)
        assert (taken.role, taken.state) == (Ticket.Role.AUTHOR, Ticket.State.PR_OPENED)

    def test_a_branch_two_live_tickets_have_a_worktree_on_is_not_taken(self) -> None:
        for number in (3, 4):
            ticket = Ticket.objects.create(
                overlay="t3-teatree",
                issue_url=f"https://gitlab.com/acme/widgets/-/issues/{number}",
                role=Ticket.Role.AUTHOR,
                state=Ticket.State.CODED,
            )
            Worktree.objects.create(ticket=ticket, overlay="t3-teatree", repo_path=SLUG, branch=BRANCH)

        self.assert_untaken_twice_said_once("already works on")

        assert not Ticket.objects.filter(issue_url=MR_URL).exists()

    def test_an_ignored_held_or_merged_row_is_left_as_it_is(self) -> None:
        for state in (Ticket.State.IGNORED, Ticket.State.ON_HOLD, Ticket.State.MERGED):
            with self.subTest(state=state):
                Ticket.objects.all().delete()
                reset_throttle()
                row = self.own_review_row(state=state)

                self.assert_untaken_twice_said_once(f"from state '{state}'")

                row.refresh_from_db()
                assert (row.role, row.state) == (Ticket.Role.REVIEWER, state)

    def test_an_instance_that_opens_no_ticket_for_it_takes_none(self) -> None:
        self.enterContext(patch.dict(os.environ, {AUTO_TICKETS_SETTING: "intake"}))

        self.assert_untaken_twice_said_once("opens no ticket for our own merge requests")

        assert not Ticket.objects.exists()

    def test_a_repository_the_overlay_does_not_declare_rolls_the_whole_take_back(self) -> None:
        self.declared.names = []
        reviewed = self.own_review_row()

        self.assert_untaken_twice_said_once("the overlay does not declare")

        reviewed.refresh_from_db()
        assert (reviewed.role, reviewed.state, reviewed.extra) == (
            Ticket.Role.REVIEWER,
            Ticket.State.REVIEW_DELIVERED,
            {},
        )
        assert not reviewed.transitions.exists()

    def test_a_merge_request_no_overlay_owns_is_not_taken(self) -> None:
        self.enterContext(patch("teatree.core.overlay_loader.infer_overlay_for_url", return_value=""))

        self.assert_untaken_twice_said_once("no overlay owns it")

        assert not Ticket.objects.exists()


class TestWithNoAliasTheLoginOurTokenSignsInAsIsTheOwnersOnlyOnAPersonalInstance(_TakeCase):
    owner_alias = False
    our_token_signs_in_as = OWNER

    def test_a_personal_instance_takes_the_merge_request_its_token_wrote(self) -> None:
        self.enterContext(patch.dict(os.environ, {MODE_SETTING: "personal"}))

        self.tick()

        taken = Ticket.objects.get(issue_url=MR_URL)
        assert (taken.role, taken.state, taken.extra["branch"]) == (Ticket.Role.AUTHOR, Ticket.State.PR_OPENED, BRANCH)

    def test_a_company_instance_leaves_what_its_token_wrote_to_the_factory(self) -> None:
        self.enterContext(patch.dict(os.environ, {MODE_SETTING: "company"}))

        self.assert_untaken_twice_said_once("not the owner, so it is not taken as ours (factory)")

        assert not Ticket.objects.exists()


class TestTheOwnReviewsHoldStartsOneFixRoundPerHead(_TakeCase):
    def test_a_hold_starts_one_round_and_the_same_head_never_a_second(self) -> None:
        self.tick()
        self.hold_at(HEAD_ONE)

        self.tick()
        (first,) = self.rounds()
        assert first.ticket.issue_url == MR_URL
        assert "recorded findings via" in first.execution_reason

        Task.objects.filter(pk=first.pk).update(status=Task.Status.COMPLETED)
        self.tick()
        assert self.rounds() == [first]

        self.hold_at(HEAD_TWO)
        self.tick(sha=HEAD_TWO)
        assert len(self.rounds()) == 2


class TestTheReviewCapCountsOnlyTheReviewsSinceTheTake(_TakeCase):
    def test_a_merge_request_reviewed_three_times_before_the_take_is_reviewed_at_its_next_head(self) -> None:
        reviewed = self.own_review_row()
        for head in (HEAD_ONE, HEAD_TWO, HEAD_THREE):
            self.hold_at(head, ticket=reviewed)
        self.tick(sha=HEAD_THREE)

        self.tick(sha=HEAD_FOUR)

        armed = AutoReviewDispatch.objects.get(pr_url=MR_URL, head_sha=HEAD_FOUR)
        assert armed.task is not None
        assert (armed.task.ticket_id, armed.task.phase) == (reviewed.pk, "reviewing")
        assert not armed.task.failure_reason.startswith(SUPERSEDED_PREFIX), armed.task.failure_reason
        self.limit_dm.assert_not_called()


class TestOneUnmetCriticItemAtOneHeadIsOneRound(_TakeCase):
    def test_the_scan_starts_no_round_for_it_and_the_merge_rework_starts_the_one(self) -> None:
        self.tick()
        ticket = Ticket.objects.get(issue_url=MR_URL)
        record_plan(ticket)
        CriticVerdict.record_from_envelope(
            ticket=ticket,
            transition="merge",
            head_sha=HEAD_ONE,
            envelope={
                "grader_identity": "critic-agent-7",
                "items": [{"slug": "test_value", "status": "fail", "citation": "tests/x.py:3"}],
            },
        )

        self.tick()
        rework = schedule_merge_rework(ticket, url=MR_URL, head=HEAD_ONE, lines=["test_value: tests/x.py:3"])
        self.tick()

        assert rework.task is not None
        assert self.rounds() == []
        assert list(ticket.tasks.filter(phase="coding").values_list("pk", flat=True)) == [rework.task.pk]


class TestAColleaguesMergeRequestIsLeftAsItsReview(_TakeCase):
    def test_a_held_colleague_merge_request_stays_a_review_with_no_round(self) -> None:
        review = self.own_review_row()
        self.hold_at(HEAD_ONE)

        self.tick(author=COLLEAGUE, forge=ListsEveryAuthor)

        review.refresh_from_db()
        assert (review.role, review.state) == (Ticket.Role.REVIEWER, Ticket.State.REVIEW_DELIVERED)
        assert not PullRequest.objects.filter(url=MR_URL).exists()
        assert self.rounds() == []
