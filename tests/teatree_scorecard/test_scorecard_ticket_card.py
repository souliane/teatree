"""The ticket card: stranded rounds, admission gaps, the started-ticket line, and the chain artifacts made by hand."""

import datetime as dt

import pytest
from django.test import TestCase

from teatree.core.cycle_time.work_intervals import Engagement
from teatree.core.models import Task, TaskAttempt
from teatree.scorecard.classes import CauseClass
from teatree.scorecard.hand_work import made_by_hand
from teatree.scorecard.inputs import Spend, Stranded, TaskFact, admission_tags, spend, stranded_rounds
from teatree.scorecard.moves import MoveKind, StateMove
from teatree.scorecard.ticket_card import TicketCard
from tests._scorecard_kit import at, task, ticket


def _fact(task_id: int, phase: str, ended: dt.datetime) -> TaskFact:
    return TaskFact(task_id, phase, Task.Status.COMPLETED, "", at(0), at(0), None, ended, by_hand=False)


class TestFinishedWorkThatTheForgeDidNotSee:
    def test_a_fix_round_followed_by_a_version_fourteen_hours_later_is_stranded_for_those_hours(self) -> None:
        tasks = [_fact(1, "coding", at(1))]
        versions = [at(0), at(15)]

        [found] = stranded_rounds(tasks, versions, at(20))

        assert found == Stranded(1, at(1), at(15))
        assert found.hours == pytest.approx(14.0)

    def test_a_round_followed_by_a_version_ten_minutes_later_is_not_stranded(self) -> None:
        tasks = [_fact(2, "coding", at(1))]
        versions = [at(0), at(1) + dt.timedelta(minutes=10)]

        assert stranded_rounds(tasks, versions, at(20)) == []

    def test_a_coding_round_before_the_merge_request_existed_is_not_stranded_by_itself(self) -> None:
        assert stranded_rounds([_fact(3, "coding", at(1))], [at(9)], at(20)) == []


@pytest.mark.django_db
class TestAnAdmissionGap(TestCase):
    def test_a_gap_with_no_recorded_cause_is_unclassified_and_never_own_infra(self) -> None:
        row = ticket(1)
        waited = task(row, "coding", created=at(0), admitted=at(14.8))
        fact = TaskFact(
            waited.pk, "coding", "completed", "", waited.created_at, waited.admitted_at, None, at(16), by_hand=False
        )

        tags = admission_tags([fact], at(20))

        assert [(tag.cause, tag.start, tag.end) for tag in tags] == [(CauseClass.UNCLASSIFIED, at(0), at(14.8))]

    def test_a_scheduled_start_is_the_factorys_and_only_the_rest_is_unclassified(self) -> None:
        fact = TaskFact(1, "coding", "completed", "", at(0), at(5), at(2), at(6), by_hand=False)

        tags = admission_tags([fact], at(20))

        assert [(tag.cause, tag.start, tag.end) for tag in tags] == [
            (CauseClass.FACTORY, at(0), at(2)),
            (CauseClass.UNCLASSIFIED, at(2), at(5)),
        ]


class TestTheChainArtifactsMadeByHand:
    def test_a_waiver_is_always_a_persons_and_the_rest_are_judged_by_whether_a_task_was_running(self) -> None:
        running = [Engagement(at(0), at(3), 1)]
        times = {"attestation": at(2), "rubric": at(5), "grades": None, "waiver": at(2)}

        assert made_by_hand(times, running) == ["rubric", "waiver"]


class TestTheLineTheOwnerReads:
    def test_the_ticket_line_names_scored_external_and_unclassified_hours_and_the_moves(self) -> None:
        card = TicketCard(
            ticket_id=1,
            number="654",
            window_start=at(0),
            window_end=at(31.7),
            hours={
                "factory": 9.4,
                "own_infra": 1.2,
                "external_owner": 10.0,
                "external_review": 5.0,
                "external_outage": 0.0,
                "unclassified": 6.1,
            },
            working_hours=4.0,
            tasks=38,
            failed=17,
            failures={},
            failure_classes={},
            moves=(
                *(StateMove(at(i), "tested", "work_started", "rework", MoveKind.BACKWARD) for i in range(5)),
                *(StateMove(at(i), "work_started", "plan_recorded", "plan", MoveKind.REPEATED) for i in range(9)),
            ),
            stranded=(Stranded(1, at(1), at(14)), Stranded(2, at(15), at(29))),
            human_touches=({"kind": "hand_cancel"},) * 4,
            cost_usd=12.0,
        )

        assert card.one_line() == (
            "Scorecard ticket #654: factory 9.4 h scored (own infra 1.2 h), external 15.0 h, unclassified 6.1 h, "
            "elapsed 31.7 h; 38 tasks, 17 failed; 5 back, 9 repeated moves; 2 stranded (27.0 h); 4 human touches."
        )


class TestStrandedHoursCountOverlapsOnce:
    def test_two_rounds_waiting_for_the_same_push_count_the_shared_hours_once(self) -> None:
        card = TicketCard(
            ticket_id=1,
            number="1",
            window_start=at(0),
            window_end=at(30),
            hours=dict.fromkeys(CauseClass, 0.0),
            working_hours=0.0,
            tasks=2,
            failed=0,
            failures={},
            failure_classes={},
            moves=(),
            stranded=(Stranded(1, at(1), at(15)), Stranded(2, at(5), at(15)), Stranded(3, at(20), at(22))),
            human_touches=(),
            cost_usd=0.0,
        )

        assert card.stranded_hours == pytest.approx(16.0)


@pytest.mark.django_db
class TestWhatTheTicketSpent(TestCase):
    def test_the_spend_names_the_estimated_share_of_the_cost_and_every_token(self) -> None:
        row = ticket(7)
        ran = task(row, "coding", created=at(0))
        TaskAttempt.objects.create(
            task=ran, exit_code=0, cost_usd=3.0, cost_is_estimated=True, input_tokens=100, output_tokens=20
        )
        TaskAttempt.objects.create(
            task=ran,
            exit_code=0,
            cost_usd=1.0,
            cost_is_estimated=False,
            cache_read_tokens=1000,
            cache_write_tokens=300,
            output_tokens=5,
        )

        spent = spend(row.pk)

        assert spent == Spend(cost_usd=4.0, estimated_usd=3.0, tokens=1425)
        assert spent.estimated_share == pytest.approx(0.75)

    def test_a_ticket_that_cost_nothing_has_no_estimated_share(self) -> None:
        assert spend(ticket(8).pk) == Spend(0.0, 0.0, 0)
        assert spend(ticket(9).pk).estimated_share == pytest.approx(0.0)


class TestTheStoredCardCarriesTheSpend:
    def test_the_estimated_share_and_the_tokens_are_stored_with_the_cost(self) -> None:
        card = TicketCard(
            ticket_id=1,
            number="1",
            window_start=at(0),
            window_end=at(2),
            hours=dict.fromkeys(CauseClass, 0.0),
            working_hours=0.0,
            tasks=1,
            failed=0,
            failures={},
            failure_classes={},
            moves=(),
            stranded=(),
            human_touches=(),
            cost_usd=4.0,
            cost_estimated_share=0.754,
            tokens=1425,
        )

        stored = card.to_dict()

        assert (stored["cost_usd"], stored["cost_estimated_share"], stored["tokens"]) == (4.0, 0.75, 1425)
