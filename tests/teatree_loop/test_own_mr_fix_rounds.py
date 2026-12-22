"""A red required job on an open own merge request becomes one fix-round task within one tick.

Every test drives the live ship-loop scanner (built by ``own_mr_ship_harness.ship_scanner``) over a GitLab host whose
author listing filters by author, then ``act_phase`` — the tick's own dispatch and persist step.
"""

import datetime as dt
import json
import os
import re
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import quote

import pytest
from django.test import TestCase
from django.utils import timezone

import teatree
from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.core.answering.appliers import apply_answered
from teatree.core.merge import CodeHostQuery
from teatree.core.merge.head_overlap import overlaps_remembered
from teatree.core.modelkit.fix_round_decision import round_bound
from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard, checked_fact_problems, internal_shorthand
from teatree.core.models import (
    DeferredQuestion,
    DeferredQuestionError,
    OwnMrDecision,
    OwnMrObservation,
    OwnMrStatus,
    Session,
    Task,
    Ticket,
)
from teatree.core.models.own_mr_status import STALE_AFTER
from teatree.core.models.owner_card_subject import merge_request_subject
from teatree.core.models.plan_decision import OWN_MR_FIX_ROUND_MARKER, irrelevance_of, plan_missing_refusal
from teatree.core.models.red_mr_fix_attempt import RedMrFixAttempt
from teatree.core.review.pr_inventory import OpenPrRow
from teatree.core.review.pr_next_action import FIX_CI
from teatree.core.worktree.branch_currency import predict_merge_conflicts
from teatree.loop.dispatch import dispatch
from teatree.loop.fix_dispatch import FIX_REASON_BY_KIND
from teatree.loop.own_mr_fix_rounds import CARD_PREFIX, apply_answer, bound_marker, start_fix_round
from teatree.loop.own_mr_status import record_own_mr_status
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.phases import act_phase
from teatree.loop.pr_stall import repair_stalled_prs
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.my_prs_ci import reset_ci_memo
from teatree.loop.scanners.own_mr_ci_facts import RedPipelineFacts
from teatree.loop.tick import TickReport
from teatree.utils.pr_ref import PrRef
from tests._overlay_hooks import stub_overlay
from tests.factories import PullRequestFactory, planned_ticket
from tests.teatree_backends._gitlab_wire import GitLabWire
from tests.teatree_core.merge.overlap_helpers import RecordingForge, git, make_three_heads
from tests.teatree_loop.own_mr_ship_harness import BOT as _BOT
from tests.teatree_loop.own_mr_ship_harness import HEAD_FOUR as _HEAD_FOUR
from tests.teatree_loop.own_mr_ship_harness import HEAD_ONE as _HEAD_ONE
from tests.teatree_loop.own_mr_ship_harness import HEAD_THREE as _HEAD_THREE
from tests.teatree_loop.own_mr_ship_harness import HEAD_TWO as _HEAD_TWO
from tests.teatree_loop.own_mr_ship_harness import MR_URL as _MR_URL
from tests.teatree_loop.own_mr_ship_harness import OWNER as _OWNER
from tests.teatree_loop.own_mr_ship_harness import RED_FACTS as _RED_FACTS
from tests.teatree_loop.own_mr_ship_harness import SLUG as _SLUG
from tests.teatree_loop.own_mr_ship_harness import Facts as _Facts
from tests.teatree_loop.own_mr_ship_harness import Forge as _Forge
from tests.teatree_loop.own_mr_ship_harness import merge_request as _merge_request
from tests.teatree_loop.own_mr_ship_harness import ship_scanner as _ship_scanner

_A_NEWER_COMMIT = "The latest commit of the merge request is newer than the one the last fix round started from."


def store_facts(head_sha: str, facts: RedPipelineFacts = _RED_FACTS) -> None:
    OwnMrStatus.objects.record(
        OwnMrObservation(
            pr_url=_MR_URL,
            head_sha=head_sha,
            ci_status="failed",
            red=True,
            decision=OwnMrDecision.NO_ACTION,
            reason="no round created",
            facts=facts.as_payload(),
        )
    )


class _OwnMergeRequestCase(TestCase):
    def setUp(self) -> None:
        reset_ci_memo()
        self.enterContext(
            patch("teatree.hooks.foreign_mr_cli.cold_reader.mapping_setting", return_value={"gitlab.com": [_BOT]})
        )
        self.ticket = planned_ticket(
            overlay="t3-teatree",
            short_description="Show the delivery date on the summary page",
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.PR_OPENED,
            issue_url=f"https://gitlab.com/{_SLUG}/-/issues/70",
        )
        PullRequestFactory(ticket=self.ticket, url=_MR_URL, repo=_SLUG, iid="7", overlay="t3-teatree")
        self.verdict = "failed"
        self.facts = _Facts(_RED_FACTS)

    def tick(
        self,
        *,
        author: str = _BOT,
        sha: str = _HEAD_ONE,
        listed: bool = True,
        merge_fields: dict[str, object] | None = None,
        live_head: str | None = None,
    ) -> TickReport:
        forge = _Forge([_merge_request(author=author, sha=sha, merge_fields=merge_fields)] if listed else [])
        scanner = _ship_scanner(forge, verdict=lambda _url: self.verdict, facts=self.facts)
        report = TickReport(started_at=timezone.now())
        report.signals.extend(scanner.scan())
        with patch("teatree.loop.fix_dispatch._live_head", return_value=sha if live_head is None else live_head):
            act_phase(report)
        return report

    def rounds(self) -> list[Task]:
        return list(Task.objects.filter(phase="debugging").order_by("pk"))

    def finish_rounds(self) -> None:
        Task.objects.filter(phase="debugging").update(status=Task.Status.COMPLETED)


class TestRedRequiredJobProducesOneFixRound(_OwnMergeRequestCase):
    def test_a_declared_bots_red_merge_request_gets_one_round_on_its_owning_ticket(self) -> None:
        self.tick(author=_BOT)

        (task,) = self.rounds()
        assert task.ticket == self.ticket
        assert _MR_URL in task.execution_reason

    def test_an_owners_red_merge_request_gets_the_same_one_round(self) -> None:
        self.tick(author=_OWNER)

        (task,) = self.rounds()
        assert task.ticket == self.ticket

    def test_a_colleagues_red_merge_request_gets_no_round(self) -> None:
        self.tick(author="colleague-login")

        assert self.rounds() == []

    def test_a_merge_request_that_left_the_open_list_creates_nothing(self) -> None:
        self.tick(listed=False)

        assert self.rounds() == []
        assert not RedMrFixAttempt.objects.exists()

    def test_a_pending_pipeline_creates_no_task_and_the_failed_read_next_tick_creates_exactly_one(self) -> None:
        self.verdict = "pending"
        self.tick()
        assert self.rounds() == []

        self.verdict = "failed"
        self.tick()
        (task,) = self.rounds()
        assert "4711" in task.execution_reason

        self.tick()
        assert len(self.rounds()) == 1

    def test_a_new_red_head_after_the_round_finished_creates_the_next_round(self) -> None:
        self.tick(sha=_HEAD_ONE)
        self.finish_rounds()

        self.tick(sha=_HEAD_TWO)

        assert len(self.rounds()) == 2
        assert set(RedMrFixAttempt.objects.values_list("head_sha", flat=True)) == {_HEAD_ONE, _HEAD_TWO}

    def test_a_round_is_created_on_a_ticket_marked_ignored_and_after_its_earlier_tasks_failed(self) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(state=Ticket.State.IGNORED)
        Task.objects.create(
            ticket=self.ticket,
            session=Session.objects.create(ticket=self.ticket, agent_id="debugging"),
            phase="debugging",
            status=Task.Status.FAILED,
        )

        self.tick()

        (round_task,) = self.rounds()[-1:]
        assert round_task.ticket_id == self.ticket.pk
        assert round_task.status == Task.Status.PENDING

    def test_no_round_is_created_on_a_ticket_whose_pull_request_landed(self) -> None:
        for state in (Ticket.State.MERGED, Ticket.State.DELIVERED):
            with self.subTest(state=state):
                Ticket.objects.filter(pk=self.ticket.pk).update(state=state)

                self.tick()

                assert self.rounds() == []

    def test_a_head_whose_only_failed_job_may_fail_gets_no_round(self) -> None:
        project = quote(_SLUG, safe="")
        wire = GitLabWire(
            {
                f"projects/{project}/merge_requests/7": {"iid": 7, "sha": _HEAD_ONE},
                f"projects/{project}/merge_requests/7/pipelines": [
                    {"id": 4711, "status": "success", "sha": _HEAD_ONE, "source": "merge_request_event"}
                ],
                f"projects/{project}/pipelines/4711/jobs": [
                    {"id": 9001, "name": "lint-advisory", "status": "failed", "allow_failure": True},
                    {"id": 9002, "name": "backend-tests", "status": "success", "allow_failure": False},
                ],
            }
        )
        query = CodeHostQuery(ref=PrRef(slug=_SLUG, pr_id=7, host_kind="gitlab"), backend=GitLabCodeHost(client=wire))
        self.verdict = query.required_checks_status()

        self.tick()

        assert self.rounds() == []
        assert self.facts.reads == []


class TestFixRoundBrief(_OwnMergeRequestCase):
    def test_the_brief_carries_pipeline_job_failed_tests_and_the_target_branch_state(self) -> None:
        self.tick()

        (task,) = self.rounds()
        for fact in ("4711", "9001 backend-tests", "tests.widgets::test_renders", "main latest pipeline: success"):
            assert fact in task.execution_reason

    def test_an_unreadable_fact_is_named_and_the_round_is_still_created(self) -> None:
        self.facts = _Facts(RedPipelineFacts(not_read=("jobs unreadable (HTTPError)",)))

        self.tick()

        (task,) = self.rounds()
        assert "not read: jobs unreadable (HTTPError)" in task.execution_reason

    def test_the_forge_is_read_once_for_a_head_a_round_already_claimed(self) -> None:
        self.tick()
        self.tick()

        assert self.facts.reads == [(_MR_URL, _HEAD_ONE)]


class TestFixRoundBound(_OwnMergeRequestCase):
    def spend_rounds(self, heads: tuple[str, ...]) -> None:
        for head in heads:
            self.tick(sha=head)
            self.finish_rounds()

    def cards(self) -> list[DeferredQuestion]:
        return list(DeferredQuestion.objects.filter(dedupe_marker=bound_marker(_MR_URL)))

    def test_the_head_after_the_bound_posts_one_owner_card_and_no_task(self) -> None:
        with self.settings(OWN_MR_FIX_ROUNDS=2):
            self.spend_rounds((_HEAD_ONE, _HEAD_TWO))
            assert len(Task.objects.filter(phase="debugging")) == 2

            self.tick(sha=_HEAD_THREE)
            self.tick(sha=_HEAD_THREE)
            self.tick(sha=_HEAD_FOUR)

        assert len(Task.objects.filter(phase="debugging")) == 2
        (card,) = self.cards()
        assert card.audience == DeferredQuestion.Audience.ADMIN_QUESTION
        assert _MR_URL in card.evidence["checked"][0]
        assert "backend-tests" in card.evidence["checked"][0]
        assert "2 fix rounds" in card.evidence["checked"][0]
        assert card.evidence["checked"][1] == "The last error line is: AssertionError: the widget is blank."
        assert "success" in card.evidence["checked"][3]

    def test_neither_the_brief_nor_the_card_shows_a_credential_or_a_terminal_sequence_from_the_log(self) -> None:
        token = "glpat" + "-" + "k" * 20
        secret_line = (
            f"\x1b[31mERROR\x1b[0m: clone of https://ci-bot:hunter2-pass@gitlab.com/acme/widgets.git "
            f"with {token} failed " + "x" * 300
        )
        self.facts = _Facts(replace(_RED_FACTS, error_line=secret_line))
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            self.spend_rounds((_HEAD_ONE,))
            self.tick(sha=_HEAD_TWO)

        (card,) = self.cards()
        for shown in (self.rounds()[0].execution_reason, " ".join(card.evidence["checked"])):
            for leaked in ("hunter2-pass", token, "\x1b", "x" * 201):
                assert leaked not in shown
        assert card.evidence["checked"][1].startswith("The last error line is: ERROR: clone of https://ci-bot:")

    def test_the_forge_is_read_once_for_a_head_that_stays_red_past_the_bound(self) -> None:
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            self.spend_rounds((_HEAD_ONE,))
            for _ in range(3):
                self.tick(sha=_HEAD_TWO)

        assert self.facts.reads == [(_MR_URL, _HEAD_ONE), (_MR_URL, _HEAD_TWO)]
        (card,) = self.cards()
        assert "backend-tests" in card.evidence["checked"][0]

    def test_the_card_on_a_head_whose_round_finished_names_the_failing_job_and_the_target_pipeline(self) -> None:
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            self.spend_rounds((_HEAD_ONE,))
            self.tick(sha=_HEAD_ONE)

        (card,) = self.cards()
        assert "backend-tests" in card.evidence["checked"][0]
        assert "success" in card.evidence["checked"][3]
        assert self.facts.reads == [(_MR_URL, _HEAD_ONE)]

    def test_the_card_names_as_many_failing_tests_as_its_first_fact_holds_and_counts_the_rest(self) -> None:
        tests = tuple(f"tests.widgets::test_the_summary_page_renders_the_delivery_date_case_{n}" for n in range(6))
        self.facts = _Facts(replace(_RED_FACTS, failed_tests=("tests.widgets::test_rework_of_the_summary", *tests)))
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            self.spend_rounds((_HEAD_ONE,))
            self.tick(sha=_HEAD_TWO)

        (card,) = self.cards()
        first = card.evidence["checked"][0]
        assert checked_fact_problems(first) == []
        assert "test the summary page renders the delivery date case 0" in first
        assert "rework" not in first
        assert first.endswith("more after 1 fix round.")

    def test_a_round_in_flight_at_the_bound_posts_no_card(self) -> None:
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            self.tick(sha=_HEAD_ONE)
            self.tick(sha=_HEAD_TWO)

        assert self.cards() == []

    def test_a_card_for_an_unread_pipeline_still_names_the_merge_request_and_the_rounds(self) -> None:
        self.facts = _Facts(RedPipelineFacts())
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            self.spend_rounds((_HEAD_ONE,))
            self.tick(sha=_HEAD_TWO)

        (card,) = self.cards()
        assert card.evidence["checked"] == [
            f"{_MR_URL} still fails a required job after 1 fix round.",
            "The last error line is: not read.",
            _A_NEWER_COMMIT,
            "The target branch's latest pipeline is not read.",
        ]

    def test_a_real_head_a_two_line_title_and_a_long_failure_still_post_the_card_in_plain_words(self) -> None:
        first_head, second_head = "3fa9c1d27be4" + "5d" * 14, "8b07e6a4f1c2" + "9e" * 14
        self.facts = _Facts(
            replace(
                _RED_FACTS,
                failed_jobs=("9001 backend_tests 3/8", "9002 lint", "9003 e2e/checkout"),
                error_line=(
                    "FAILED tests/widgets/test_summary.py::test_renders - AssertionError: assert 1 == 2.\n"
                    f"See the job log of {second_head[:12]} above"
                ),
                target_pipeline="failed",
            )
        )
        title = {"title": "fix(widgets): summary_page shows\nthe delivery date"}
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            self.tick(sha=first_head, merge_fields=title)
            self.finish_rounds()
            self.tick(sha=second_head, merge_fields=title)

        (card,) = self.cards()
        facts = card.evidence["checked"]
        assert [problem for fact in facts for problem in checked_fact_problems(fact)] == []
        assert (
            facts[0]
            == f"{_MR_URL} still fails backend tests 3/8, lint, e2e/checkout in test renders after 1 fix round."
        )
        assert facts[1].startswith("The last error line is: FAILED test summary::test renders - AssertionError")
        assert facts[2] == _A_NEWER_COMMIT
        assert card.evidence["about"] == {
            "kind": "merge_request",
            "title": "fix(widgets): summary page shows the delivery date",
            "url": _MR_URL,
        }
        shown = " ".join([card.question, *facts, card.evidence["about"]["title"]])
        assert internal_shorthand(shown) == []
        assert first_head[:7] not in shown
        assert second_head[:7] not in shown

    def test_a_head_no_round_moved_says_so_without_naming_a_commit(self) -> None:
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            self.spend_rounds((_HEAD_ONE,))
            self.tick(sha=_HEAD_ONE)

        (card,) = self.cards()
        assert card.evidence["checked"][2] == (
            "The latest commit of the merge request is the one the last fix round started from."
        )

    def test_a_card_the_check_refuses_is_logged_in_one_line_with_its_cause_and_the_tick_goes_on(self) -> None:
        refusal = DeferredQuestionError("the card is 130 words; at most 120")
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            self.spend_rounds((_HEAD_ONE,))
            with (
                patch.object(DeferredQuestion, "record", side_effect=refusal),
                self.assertLogs("teatree.loop.own_mr_fix_rounds", level="WARNING") as logged,
            ):
                report = self.tick(sha=_HEAD_TWO)

        assert [record.getMessage() for record in logged.records] == [
            f"No owner card at the fix round bound of {_MR_URL}: the card is 130 words; at most 120"
        ]
        assert not [key for key in report.errors if key.startswith("persist:")]
        assert len(self.rounds()) == 1

    def test_the_rounds_of_a_merge_request_whose_number_extends_this_ones_are_not_counted(self) -> None:
        brief = FIX_REASON_BY_KIND[RedMrFixAttempt.Kind.CI_RED]
        longer_number_url = f"{_MR_URL}0"
        Task.objects.create(
            ticket=self.ticket,
            session=Session.objects.create(ticket=self.ticket, agent_id="debugging"),
            phase="debugging",
            status=Task.Status.COMPLETED,
            execution_reason=brief.format(pr_url=longer_number_url),
        )

        with self.settings(OWN_MR_FIX_ROUNDS=1):
            self.tick()

        first_lines = [task.execution_reason.splitlines()[0] for task in self.rounds()]
        assert first_lines == [
            brief.format(pr_url=longer_number_url),
            f"{OWN_MR_FIX_ROUND_MARKER} {brief.format(pr_url=_MR_URL)}",
        ]
        assert self.cards() == []

    def test_only_a_red_job_is_bounded(self) -> None:
        conflict = {"fix_kind": RedMrFixAttempt.Kind.MERGE_CONFLICT.value, "pr_url": _MR_URL, "head_sha": _HEAD_TWO}
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            self.spend_rounds((_HEAD_ONE,))

            started = start_fix_round(self.ticket, conflict, brief=lambda: "Resolve the conflict.")

        assert started.task is not None
        assert self.cards() == []

    def test_the_bound_is_a_positive_whole_number_whatever_the_setting_holds(self) -> None:
        for configured, expected in ((0, 1), (-4, 1), (5, 5), ("many", 3), (2.5, 3)):
            with self.subTest(configured=configured), self.settings(OWN_MR_FIX_ROUNDS=configured):
                assert round_bound() == expected


class TestAdminDecidesAtTheBound(_OwnMergeRequestCase):
    def at_the_bound(self) -> DeferredQuestion:
        self.tick(sha=_HEAD_ONE)
        self.finish_rounds()
        self.tick(sha=_HEAD_ONE)
        return DeferredQuestion.objects.get(dedupe_marker=bound_marker(_MR_URL))

    @staticmethod
    def answer(card: DeferredQuestion, text: str, via: str = DeferredQuestion.ResolvedVia.SLACK) -> None:
        card.apply_answer(text, resolved_via=via)
        overlay = stub_overlay(answer_appliers=lambda: {CARD_PREFIX: apply_answer})
        with patch("teatree.core.overlay_loader.get_all_overlays", return_value={"t3-teatree": overlay}):
            apply_answered()

    def test_the_card_offers_keep_fixing_or_smaller_steps_and_never_a_stop_or_a_take_over(self) -> None:
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            card = self.at_the_bound()

        labels = [option["label"] for option in json.loads(card.options_json)]
        assert labels == ["Keep fixing", "Smaller steps"]
        assert json.loads(card.options_json)[0]["recommended"] is True
        shown = " ".join([card.question, card.options_json, *card.evidence["checked"]]).casefold()
        assert "take over" not in shown
        assert "stop" not in shown

    def test_keep_fixing_starts_the_next_round_on_the_same_head_with_a_root_cause_brief(self) -> None:
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            card = self.at_the_bound()
            (first,) = self.rounds()

            self.answer(card, "Keep fixing")
            self.tick(sha=_HEAD_ONE)

        assert len(self.rounds()) == 2
        brief = self.rounds()[-1].execution_reason
        assert brief.startswith(f"{OWN_MR_FIX_ROUND_MARKER} Auto-scheduled red-MR fix — debug {_MR_URL}")
        for named in (f"TODO-{first.pk}", "backend-tests", "Find the root cause"):
            assert named in brief

    def test_the_next_bound_after_keep_fixing_asks_again_on_a_new_card(self) -> None:
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            self.answer(self.at_the_bound(), "Keep fixing")
            self.tick(sha=_HEAD_ONE)
            self.finish_rounds()
            self.tick(sha=_HEAD_TWO)
            self.tick(sha=_HEAD_TWO)

        assert len(self.rounds()) == 2
        pending = DeferredQuestion.objects.filter(dedupe_marker__startswith=f"{bound_marker(_MR_URL)}:")
        assert [row.answered_at for row in pending] == [None]

    def test_smaller_steps_starts_the_next_round_with_the_smaller_brief(self) -> None:
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            self.answer(self.at_the_bound(), "Smaller steps")
            self.tick(sha=_HEAD_ONE)

        assert len(self.rounds()) == 2
        assert "Fix only the first failing job" in self.rounds()[-1].execution_reason

    def test_a_stop_answer_typed_or_left_by_an_older_card_starts_no_round_and_asks_nothing_more(self) -> None:
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            self.answer(self.at_the_bound(), "Stop here")
            self.tick(sha=_HEAD_ONE)
            self.tick(sha=_HEAD_TWO)

        assert len(self.rounds()) == 1
        assert DeferredQuestion.objects.count() == 1

    def test_a_typed_go_on_or_the_older_take_over_keeps_fixing_and_the_older_leave_it_stops(self) -> None:
        for answer, rounds in (("Take over", 2), ("you fix it", 2), ("Keep fixing\nyou do it", 2), ("Leave it", 1)):
            with self.subTest(answer=answer), self.settings(OWN_MR_FIX_ROUNDS=1):
                Task.objects.filter(phase="debugging").delete()
                DeferredQuestion.objects.all().delete()
                RedMrFixAttempt.objects.all().delete()

                self.answer(self.at_the_bound(), answer)
                self.tick(sha=_HEAD_ONE)

                assert len(self.rounds()) == rounds

    def test_an_answer_no_admin_gave_changes_nothing(self) -> None:
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            self.answer(self.at_the_bound(), "Keep fixing", via=DeferredQuestion.ResolvedVia.POLICY)
            self.tick(sha=_HEAD_ONE)

        assert len(self.rounds()) == 1


class TestStallLaneSharesTheRoundBound(_OwnMergeRequestCase):
    def repair(self, row: OpenPrRow) -> str:
        with patch("teatree.loop.fix_dispatch._live_head", return_value=row.head_sha):
            return repair_stalled_prs([row])[0].action

    def stalled(self, head: str) -> OpenPrRow:
        return OpenPrRow(
            ref=f"{_SLUG}#7",
            url=_MR_URL,
            age="3h",
            next_task=FIX_CI,
            started=True,
            stall=FIX_CI,
            head_sha=head,
            decision="my_pr.failed",
        )

    def test_a_stalled_red_merge_request_spends_a_round_and_the_head_after_the_bound_posts_the_card(self) -> None:
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            queued = self.repair(self.stalled(_HEAD_ONE))
            self.finish_rounds()
            refused = self.repair(self.stalled(_HEAD_TWO))

        assert queued.startswith("queued TODO-")
        (task,) = self.rounds()
        assert f"Auto-scheduled red-MR fix — debug {_MR_URL}" in task.execution_reason
        assert "Repair the stalled PR" in task.execution_reason
        assert refused == "bound reached, card posted"
        assert DeferredQuestion.objects.filter(dedupe_marker=bound_marker(_MR_URL)).count() == 1

    def test_a_card_the_check_refuses_still_answers_for_the_stalled_row(self) -> None:
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            self.repair(self.stalled(_HEAD_ONE))
            self.finish_rounds()
            with patch.object(DeferredQuestion, "record", side_effect=DeferredQuestionError("refused")):
                refused = self.repair(self.stalled(_HEAD_TWO))

        assert refused == "bound reached, the card was refused"
        assert len(self.rounds()) == 1

    def test_a_stalled_merge_request_awaits_a_readable_head_before_spending_a_round(self) -> None:
        with patch("teatree.loop.fix_dispatch._live_head", return_value=""):
            repair_stalled_prs([self.stalled(_HEAD_ONE)])

        assert not self.rounds()
        assert not RedMrFixAttempt.objects.exists()

    def test_a_stall_round_and_the_card_at_the_bound_carry_the_facts_the_last_tick_stored_for_the_head(self) -> None:
        store_facts(_HEAD_ONE)
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            self.repair(self.stalled(_HEAD_ONE))
            self.finish_rounds()
            refused = self.repair(self.stalled(_HEAD_ONE))

        (task,) = self.rounds()
        for fact in ("4711", "9001 backend-tests", "tests.widgets::test_renders", "main latest pipeline: success"):
            assert fact in task.execution_reason
        assert refused == "bound reached, card posted"
        (card,) = DeferredQuestion.objects.filter(dedupe_marker=bound_marker(_MR_URL))
        assert "backend-tests" in card.evidence["checked"][0]
        assert "success" in card.evidence["checked"][3]

    def test_a_stalled_merge_conflict_is_not_counted_as_a_red_round(self) -> None:
        row = OpenPrRow(
            ref=f"{_SLUG}#7",
            url=_MR_URL,
            age="3h",
            next_task="Resolve conflict",
            started=True,
            stall="Resolve conflict",
            head_sha=_HEAD_ONE,
            decision="flag_conflict",
        )
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            result = self.repair(row)
            self.finish_rounds()
            again = self.repair(replace(row, head_sha=_HEAD_TWO))

        assert result.startswith("queued TODO-")
        assert again.startswith("queued TODO-")


class TestOwnMergeRequestStatusRecord(_OwnMergeRequestCase):
    def status(self) -> OwnMrStatus:
        return OwnMrStatus.objects.get(pr_url=_MR_URL)

    def test_a_red_head_records_its_pipeline_facts_and_the_round_in_flight(self) -> None:
        self.tick()

        row = self.status()
        assert (row.head_sha, row.ci_status, row.pipeline_id) == (_HEAD_ONE, "failed", "4711")
        assert (row.decision, row.reason, row.red_ticks) == (OwnMrDecision.ROUND_IN_FLIGHT, "round 1 in flight", 1)
        assert row.facts["failed_jobs"] == ["9001 backend-tests"]
        assert row.facts["target_pipeline"] == "success"

    def test_a_pending_pipeline_records_its_reason_and_no_red_tick(self) -> None:
        self.verdict = "pending"

        self.tick()

        row = self.status()
        assert (row.decision, row.reason, row.red_ticks) == (OwnMrDecision.NO_ACTION, "pending", 0)

    def test_a_head_keeps_its_facts_and_counts_its_red_ticks_across_ticks_that_read_nothing_new(self) -> None:
        self.tick()
        self.tick()

        row = self.status()
        assert (row.red_ticks, row.pipeline_id, row.facts["failed_jobs"]) == (2, "4711", ["9001 backend-tests"])

    def test_the_merge_state_each_tick_read_is_recorded_beside_the_facts_the_head_keeps(self) -> None:
        self.tick(merge_fields={"detailed_merge_status": "mergeable", "has_conflicts": False})
        assert self.status().facts["merge_state"] == {"merge_status": "mergeable", "conflicts": False}

        self.tick(merge_fields={"detailed_merge_status": "need_rebase", "has_conflicts": True})

        facts = self.status().facts
        assert facts["merge_state"] == {"merge_status": "need_rebase", "conflicts": True}
        assert (facts["pipeline_id"], facts["failed_jobs"]) == ("4711", ["9001 backend-tests"])

    def test_a_new_head_restarts_the_red_count(self) -> None:
        self.tick(sha=_HEAD_ONE)
        self.tick(sha=_HEAD_ONE)
        self.finish_rounds()

        self.tick(sha=_HEAD_TWO)

        assert (self.status().head_sha, self.status().red_ticks) == (_HEAD_TWO, 1)

    def test_the_head_after_the_bound_records_that_the_owner_card_was_posted(self) -> None:
        with self.settings(OWN_MR_FIX_ROUNDS=1):
            self.tick(sha=_HEAD_ONE)
            self.finish_rounds()
            self.tick(sha=_HEAD_TWO)

        row = self.status()
        assert (row.decision, row.reason) == (OwnMrDecision.OWNER_CARD, "bound reached, card posted")

    def test_a_merge_request_that_left_the_list_is_forgotten_once_unseen_past_the_grace(self) -> None:
        self.tick()
        other = ScanSignal(
            kind="my_pr.open",
            summary="another merge request",
            payload={
                "url": f"https://gitlab.com/{_SLUG}/-/merge_requests/9",
                "head_sha": _HEAD_ONE,
                "status": "success",
            },
        )

        record_own_mr_status([other], now=timezone.now() + STALE_AFTER + dt.timedelta(minutes=1))

        assert not OwnMrStatus.objects.filter(pr_url=_MR_URL).exists()
        assert OwnMrStatus.objects.filter(pr_url=other.payload["url"]).exists()


class TestRedHeadNobodyActsOn(_OwnMergeRequestCase):
    def test_a_head_red_for_more_than_three_ticks_with_no_round_and_no_card_is_unattended(self) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(state=Ticket.State.MERGED)

        for _ in range(3):
            self.tick()
        assert not OwnMrStatus.objects.stuck().exists()

        self.tick()
        (row,) = OwnMrStatus.objects.stuck()
        assert (row.pr_url, row.red_ticks, row.reason) == (_MR_URL, 4, "no round created")
        assert self.rounds() == []

    def test_a_head_whose_round_is_in_flight_is_never_unattended(self) -> None:
        for _ in range(5):
            self.tick()

        assert OwnMrStatus.objects.get(pr_url=_MR_URL).red_ticks == 5
        assert not OwnMrStatus.objects.stuck().exists()

    def idle_on(self, head: str) -> None:
        self.tick(sha=head)
        self.finish_rounds()
        for _ in range(3):
            self.tick(sha=head)

    def test_a_head_whose_round_finished_without_a_new_head_asks_once_and_never_reads_as_stuck(self) -> None:
        self.tick(sha=_HEAD_ONE)
        self.finish_rounds()
        for _ in range(6):
            self.tick(sha=_HEAD_ONE)
            assert not OwnMrStatus.objects.stuck().exists()

        (card,) = DeferredQuestion.objects.filter(dedupe_marker=bound_marker(_MR_URL, _HEAD_ONE))
        assert card.evidence["checked"][0] == f"{_MR_URL} still fails backend-tests in test renders after 1 fix round."
        assert len(self.rounds()) == 1
        row = OwnMrStatus.objects.get(pr_url=_MR_URL)
        assert (row.decision, row.reason) == (OwnMrDecision.OWNER_CARD, "bound reached, card posted")

    def test_an_open_card_the_round_raised_about_the_merge_request_counts_as_asking_the_owner(self) -> None:
        self.tick(sha=_HEAD_ONE)
        self.finish_rounds()
        DeferredQuestion.record(
            "May I close this merge request, which holds no change?",
            dedupe_marker="close-empty-mr:widgets-7",
            card=QuestionCard(
                decision=AdminDecision.IRREVERSIBLE,
                checked=(f"{_MR_URL} changes no file.",),
                blocker="Only an admin closes a merge request the factory did not open by mistake.",
                why="A red merge request with no change cannot be fixed by another round.",
                options=(
                    CardOption("Close it", "I close the merge request.", recommended=True),
                    CardOption("Leave it open", "I do nothing more on it."),
                ),
                about=merge_request_subject(_MR_URL, "Change the widget"),
            ),
        )

        for _ in range(5):
            self.tick(sha=_HEAD_ONE)
            assert not OwnMrStatus.objects.stuck().exists()

        row = OwnMrStatus.objects.get(pr_url=_MR_URL)
        assert row.decision == OwnMrDecision.OWNER_CARD
        assert not DeferredQuestion.objects.filter(dedupe_marker__startswith=CARD_PREFIX).exists()
        assert len(self.rounds()) == 1

    def test_a_new_head_after_that_card_gets_its_round_and_its_own_card_once_it_idles_too(self) -> None:
        self.idle_on(_HEAD_ONE)
        self.tick()

        self.idle_on(_HEAD_TWO)
        self.tick(sha=_HEAD_TWO)

        assert len(self.rounds()) == 2
        markers = set(DeferredQuestion.objects.values_list("dedupe_marker", flat=True))
        assert markers == {bound_marker(_MR_URL, _HEAD_ONE), bound_marker(_MR_URL, _HEAD_TWO)}


class TestClaimThatMintedNoRoundIsReleased(_OwnMergeRequestCase):
    def tick_reading_live_head(self, live_head: str) -> None:
        self.tick(sha=_HEAD_ONE, live_head=live_head)

    def claims(self) -> int:
        return RedMrFixAttempt.objects.filter(pr_url=_MR_URL, head_sha=_HEAD_ONE).count()

    def test_a_moved_head_stays_available_for_dispatch_on_the_next_tick(self) -> None:
        self.tick_reading_live_head(_HEAD_TWO)
        assert (self.claims(), self.rounds()) == (0, [])
        assert OwnMrStatus.objects.get(pr_url=_MR_URL).reason == "no round created"

        self.tick_reading_live_head(_HEAD_ONE)

        (task,) = self.rounds()
        assert (self.claims(), task.status) == (1, Task.Status.PENDING)
        assert OwnMrStatus.objects.get(pr_url=_MR_URL).reason == "round 1 in flight"

    def test_the_stall_lane_repairs_a_head_claimed_without_a_round(self) -> None:
        RedMrFixAttempt.claim(pr_url=_MR_URL, head_sha=_HEAD_ONE)
        stalled = OpenPrRow(
            ref=f"{_SLUG}#7",
            url=_MR_URL,
            age="3h",
            next_task=FIX_CI,
            started=True,
            stall=FIX_CI,
            head_sha=_HEAD_ONE,
            decision="my_pr.failed",
        )

        with patch("teatree.loop.fix_dispatch._live_head", return_value=_HEAD_ONE):
            (repair,) = repair_stalled_prs([stalled])

        assert repair.action.startswith("queued TODO-")
        assert (self.claims(), len(self.rounds())) == (1, 1)


def test_the_fix_claim_is_taken_through_the_round_rule_only() -> None:
    takes_a_claim = re.compile(r"(?<!def )\bclaim_red_mr_fix\(|RedMrFixAttempt\.claim(_activity)?\(")
    callers = {
        path.name for path in Path(teatree.__file__).parent.rglob("*.py") if takes_a_claim.search(path.read_text())
    }

    assert callers == {"dispatch_gates.py", "own_mr_fix_rounds.py"}


class TestFactsOfAFixSignal(_OwnMergeRequestCase):
    def test_the_facts_the_signal_carries_win_over_the_ones_stored_for_the_head(self) -> None:
        store_facts(_HEAD_ONE, RedPipelineFacts(pipeline_id="1"))
        carried = RedPipelineFacts(pipeline_id="2").as_payload()

        facts = RedPipelineFacts.for_signal({"ci_facts": carried, "head_sha": _HEAD_ONE}, url=_MR_URL)

        assert facts == RedPipelineFacts(pipeline_id="2")

    def test_a_signal_with_no_facts_reads_the_ones_stored_for_its_own_head_only(self) -> None:
        store_facts(_HEAD_ONE)

        assert RedPipelineFacts.for_signal({"head_sha": _HEAD_ONE}, url=_MR_URL) == _RED_FACTS
        assert RedPipelineFacts.for_signal({"head_sha": _HEAD_TWO}, url=_MR_URL) is None
        assert RedPipelineFacts.for_signal({}, url=_MR_URL) is None


@pytest.mark.real_open_heads
class TestEitherPathStartsOneRoundOnAnUnplannedOwnMergeRequest(TestCase):
    """The scanned dispatch and the stall repair share one gate: no plan needed, and an older overlap holds it."""

    _OLDER, _CONFLICTING, _OWN = 5, 6, 7

    def setUp(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        origin, shas = make_three_heads(tmp)
        clone = tmp / "workspace" / "widgets"
        git(tmp, "clone", "-q", str(origin), str(clone))
        git(clone, "remote", "set-url", "origin", f"https://gitlab.com/{_SLUG}.git")
        self.enterContext(patch.dict(os.environ, {"T3_WORKSPACE_DIR": str(tmp / "workspace")}))
        self.heads = {self._OLDER: shas["a"], self._CONFLICTING: shas["b"], self._OWN: shas["c"]}
        self.enterContext(
            patch(
                "teatree.loop.fix_dispatch._live_head", side_effect=lambda url: self.heads[int(url.rsplit("/", 1)[1])]
            )
        )
        listing = RecordingForge([{"number": pr, "head": {"sha": sha}, "body": ""} for pr, sha in self.heads.items()])
        self.enterContext(
            patch.object(
                CodeHostQuery,
                "for_ref",
                side_effect=lambda ref, **_: SimpleNamespace(
                    backend=listing, live_head_read=lambda: LiveHeadRead.of(self.heads[ref.pr_id])
                ),
            )
        )
        self.enterContext(
            patch(
                "teatree.source_activity.findings.GitLabMergeRequest.for_url",
                return_value=SimpleNamespace(discussions=list),
            )
        )
        self.tickets = {pr: self._unplanned(pr) for pr in (self._CONFLICTING, self._OWN)}

    @staticmethod
    def _url(pr: int) -> str:
        return f"https://gitlab.com/{_SLUG}/-/merge_requests/{pr}"

    def _unplanned(self, pr: int) -> Ticket:
        ticket = Ticket.objects.create(
            issue_url=self._url(pr), overlay="t3-teatree", role=Ticket.Role.AUTHOR, state=Ticket.State.REVIEW_REQUESTED
        )
        PullRequestFactory(ticket=ticket, url=self._url(pr), repo=_SLUG, iid=str(pr))
        return ticket

    def scanned(self, pr: int) -> list[Task]:
        signal = ScanSignal(
            kind="my_pr.findings_to_fix",
            summary=f"PR #{pr} has 2 unresolved review findings to fix",
            payload={
                "url": self._url(pr),
                "head_sha": self.heads[pr],
                "overlay": "t3-teatree",
                "draft_count": 2,
                "activity_key": 900 + pr,
                "fix_kind": RedMrFixAttempt.Kind.REVIEW_FINDINGS.value,
            },
        )
        return persist_agent_actions(dispatch([signal]))

    def stalled(self, pr: int) -> str:
        row = OpenPrRow(
            ref=f"{_SLUG}!{pr}",
            url=self._url(pr),
            age="2 d",
            next_task="Fix review findings",
            started=True,
            stall="Fix review findings",
            head_sha=self.heads[pr],
            decision="my_pr.findings_to_fix",
        )
        return repair_stalled_prs([row])[0].action

    def rounds(self, pr: int) -> list[Task]:
        return list(self.tickets[pr].tasks.filter(phase="debugging"))

    def test_the_scanned_requested_changes_start_one_round_without_a_plan(self) -> None:
        (task,) = self.scanned(self._OWN)

        assert self.rounds(self._OWN) == [task]
        assert plan_missing_refusal(task.ticket, phase="debugging", task=task) is None
        assert "overlap_refusal" not in self.tickets[self._OWN].extra
        assert self.scanned(self._OWN) == []
        assert len(self.rounds(self._OWN)) == 1

    def test_an_unplanned_issue_ticket_owning_the_merge_request_takes_the_scanned_round_itself(self) -> None:
        owner = Ticket.objects.create(
            issue_url=f"https://gitlab.com/{_SLUG}/-/issues/70",
            overlay="t3-teatree",
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.REVIEW_REQUESTED,
        )
        self.tickets[self._OWN].pull_requests.update(ticket=owner)

        (task,) = self.scanned(self._OWN)

        assert (task.phase, task.ticket_id) == ("debugging", owner.pk)
        assert irrelevance_of(task) is None

    def test_the_stalled_requested_changes_start_one_round_without_a_plan(self) -> None:
        action = self.stalled(self._OWN)

        (task,) = self.rounds(self._OWN)
        assert action == f"queued TODO-{task.pk} debugging"
        assert plan_missing_refusal(task.ticket, phase="debugging", task=task) is None
        assert self.stalled(self._OWN) == f"in flight: TODO-{task.pk} debugging"

    def test_a_scanned_merge_request_an_older_open_one_conflicts_with_gets_no_round(self) -> None:
        assert self.scanned(self._CONFLICTING) == []

        ticket = Ticket.objects.get(pk=self.tickets[self._CONFLICTING].pk)
        assert f"conflicts with the older open {_SLUG}#{self._OLDER}" in ticket.extra["overlap_refusal"]
        assert self.rounds(self._CONFLICTING) == []

    def test_a_stalled_merge_request_an_older_open_one_conflicts_with_gets_no_round(self) -> None:
        action = self.stalled(self._CONFLICTING)

        ticket = Ticket.objects.get(pk=self.tickets[self._CONFLICTING].pk)
        assert action.startswith(f"waits: {_SLUG}#{self._CONFLICTING} conflicts with the older open")
        assert f"conflicts with the older open {_SLUG}#{self._OLDER}" in ticket.extra["overlap_refusal"]
        assert self.rounds(self._CONFLICTING) == []
        assert not RedMrFixAttempt.objects.filter(pr_url=self._url(self._CONFLICTING)).exists()

    def test_one_tick_compares_a_held_merge_request_once_for_both_paths(self) -> None:
        comparisons = self.enterContext(
            patch("teatree.core.merge.head_overlap.predict_merge_conflicts", wraps=predict_merge_conflicts)
        )

        with overlaps_remembered():
            self.scanned(self._CONFLICTING)
            compared = comparisons.call_count
            action = self.stalled(self._CONFLICTING)

        assert compared > 0
        assert action.startswith("waits: ")
        assert comparisons.call_count == compared
