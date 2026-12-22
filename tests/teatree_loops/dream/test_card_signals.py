"""A card's own record shows where a person had to step in: asked again, never applied, asked about, chased."""

from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from django.db.models import F
from django.test import TestCase
from django.utils import timezone

from teatree.core.models import ConsolidatedMemory, DeferredQuestion, DreamRunMarker, blocked_step
from teatree.loops.dream import engine
from teatree.loops.dream.card_corpus import card_members
from teatree.loops.dream.engine import DistilledCluster, DistillPolicy, run_consolidation
from teatree.loops.dream.replay import ConsolidationExtract, enumerate_members
from teatree.types import START_TICKET_CARD
from tests.teatree_loops.dream._cards import register_people, reply, settled_card

_NO_PROJECTS = Path("/nonexistent-projects-dir")
_QUESTION = "Shall I raise the retry limit?"
_RAISED_AGAIN = {"slack_ts": "1700000001.000100", "thread_ts": "1700000001.000100"}
_CARD_EVIDENCE = {"decision": "architecture", "checked": ["The run found a lesson."], "why": "Only you decide."}
_ABOUT_NIGHTLY = {**_CARD_EVIDENCE, "subject": "the nightly job"}
_ABOUT_WEEKLY = {**_CARD_EVIDENCE, "subject": "the weekly job"}


def _no_clusters(_extract: ConsolidationExtract) -> list[DistilledCluster]:
    return []


def _pass(*, dry_run: bool = False) -> None:
    def members(*, since: datetime | None) -> list:
        return enumerate_members(since=since, projects_dir=_NO_PROJECTS, task_output_roots=[])

    with patch.object(engine, "enumerate_members", side_effect=members):
        run_consolidation(overlay="", since=None, dry_run=dry_run, distill=DistillPolicy(_no_clusters))


def _let_pass(card: DeferredQuestion, elapsed: timedelta) -> None:
    DeferredQuestion.objects.filter(pk=card.pk).update(
        created_at=F("created_at") - elapsed, answered_at=F("answered_at") - elapsed
    )


def _findings() -> dict[str, ConsolidatedMemory]:
    rows = ConsolidatedMemory.objects.filter(cluster_key__startswith="card-")
    return {row.cluster_key.split("-")[1]: row for row in rows}


class _CardPassTestCase(TestCase):
    def setUp(self) -> None:
        super().setUp()
        register_people()


class TestAnAnsweredCardRaisedAgain(_CardPassTestCase):
    def test_is_a_finding_naming_the_step_citing_the_card_raised_again_and_pointing_at_the_module_that_owns_it(
        self,
    ) -> None:
        settled_card(created_ago=timedelta(hours=9), waited=timedelta(hours=1))
        again = settled_card(created_ago=timedelta(hours=5), waited=timedelta(hours=1), **_RAISED_AGAIN)
        [member] = [member for member in card_members(since=None) if member.path.name == str(again.pk)]

        _pass()

        row = _findings()["asked_again"]
        assert row.rule == (
            "Card finding: the factory asked an answered question again; "
            "it should find the earlier answer instead of raising the card."
        )
        assert row.verified_citation == f"card {again.pk}"
        assert row.source_files == [str(member.path)]
        assert row.durable_destination == "src/teatree/core/models/deferred_question.py"
        assert row.status == ConsolidatedMemory.Status.VERIFIED

    def test_is_a_finding_when_the_card_is_raised_again_in_a_later_pass_than_the_one_that_read_the_first(self) -> None:
        first = settled_card(created_ago=timedelta(hours=9), waited=timedelta(hours=1))
        _pass()
        assert DreamRunMarker.objects.card_watermark() == first.answered_at

        again = settled_card(created_ago=timedelta(hours=5), waited=timedelta(hours=1), **_RAISED_AGAIN)
        reply("Thanks, go ahead.", ts="1700000001.000200", root=_RAISED_AGAIN["thread_ts"], ago=timedelta(hours=2))
        _pass()

        assert set(_findings()) == {"asked_again"}
        assert _findings()["asked_again"].verified_citation == f"card {again.pk}"

    def test_a_question_whose_earlier_card_was_never_answered_is_no_finding(self) -> None:
        settled_card(created_ago=timedelta(hours=9), answered_at=None, dismissed_at=timezone.now() - timedelta(hours=8))
        settled_card(created_ago=timedelta(hours=5), waited=timedelta(hours=1), **_RAISED_AGAIN)

        _pass()

        assert _findings() == {}

    def test_a_constant_question_raised_for_another_digest_is_no_finding(self) -> None:
        settled_card(created_ago=timedelta(hours=9), waited=timedelta(hours=1), dedupe_marker="dream-lesson:aaaa")
        settled_card(
            created_ago=timedelta(hours=5),
            waited=timedelta(hours=1),
            dedupe_marker="dream-lesson:bbbb",
            **_RAISED_AGAIN,
        )

        _pass()

        assert "asked_again" not in _findings()

    def test_is_a_finding_when_the_card_is_raised_again_under_the_marker_chain_of_the_answered_one(self) -> None:
        first = settled_card(
            created_ago=timedelta(hours=9), waited=timedelta(hours=1), dedupe_marker="dream-lesson:aaaa"
        )
        settled_card(
            created_ago=timedelta(hours=5),
            waited=timedelta(hours=1),
            dedupe_marker=f"dream-lesson:aaaa:{first.pk}",
            **_RAISED_AGAIN,
        )

        _pass()

        assert "asked_again" in _findings()

    def test_a_constant_question_raised_about_another_subject_is_no_finding(self) -> None:
        settled_card(created_ago=timedelta(hours=9), waited=timedelta(hours=1), evidence=_ABOUT_NIGHTLY)
        settled_card(created_ago=timedelta(hours=5), waited=timedelta(hours=1), evidence=_ABOUT_WEEKLY, **_RAISED_AGAIN)

        _pass()

        assert _findings() == {}

    def test_a_card_nobody_had_to_step_into_is_no_finding(self) -> None:
        settled_card(dedupe_marker=f"{START_TICKET_CARD}12", applied_at=timezone.now())

        _pass()

        assert _findings() == {}

    def test_a_card_read_again_after_a_later_reply_records_no_second_row(self) -> None:
        settled_card(created_ago=timedelta(hours=9), waited=timedelta(hours=1))
        settled_card(created_ago=timedelta(hours=5), waited=timedelta(hours=1), **_RAISED_AGAIN)
        _pass()
        reply("Thanks, go ahead.", ts="1700000001.000200", root=_RAISED_AGAIN["thread_ts"], ago=timedelta(hours=2))

        _pass()

        assert ConsolidatedMemory.objects.filter(cluster_key__startswith="card-asked_again").count() == 1


class TestAnAnswerNotApplied(_CardPassTestCase):
    def test_a_card_an_applier_owns_that_stays_unapplied_an_hour_after_its_answer_is_a_finding(self) -> None:
        card = settled_card(dedupe_marker=f"{START_TICKET_CARD}12", created_ago=timedelta(hours=5))

        _pass()

        row = _findings()["not_applied"]
        assert row.verified_citation == f"card {card.pk}"
        assert row.durable_destination == "src/teatree/core/answering/appliers.py"

    def test_an_answer_within_its_hour_and_a_card_read_when_its_work_runs_are_no_finding(self) -> None:
        settled_card(
            created_ago=timedelta(minutes=20),
            waited=timedelta(minutes=5),
            dedupe_marker=f"{START_TICKET_CARD}13",
        )
        settled_card(
            "Shall I retry the blocked step?",
            slack_ts="1700000001.000100",
            thread_ts="1700000001.000100",
            dedupe_marker=f"{blocked_step.MARKER_PREFIX}7:repeated_failure:abc",
        )

        _pass()

        assert _findings() == {}

    def test_a_card_no_code_reads_that_stays_unapplied_after_its_answer_is_a_finding(self) -> None:
        card = settled_card("Shall I open the pull request now?", dedupe_marker="plain-question")

        _pass()

        assert _findings()["not_applied"].verified_citation == f"card {card.pk}"

    def test_an_answer_read_inside_its_hour_is_left_for_the_pass_that_follows_it_and_judged_then(self) -> None:
        card = settled_card(
            dedupe_marker=f"{START_TICKET_CARD}12", created_ago=timedelta(minutes=20), waited=timedelta(minutes=10)
        )

        _pass()
        assert DreamRunMarker.objects.card_watermark() is None

        _let_pass(card, timedelta(hours=3))
        _pass()

        assert _findings()["not_applied"].verified_citation == f"card {card.pk}"


class TestRepliesUnderACard(_CardPassTestCase):
    def test_a_question_before_the_answer_says_the_card_was_unclear(self) -> None:
        card = settled_card(created_ago=timedelta(hours=6), waited=timedelta(hours=4))
        reply("what does raising the limit change?", ts="1700000000.000200", ago=timedelta(hours=5))

        _pass()

        row = _findings()["asked_meaning"]
        assert row.verified_citation == f"card {card.pk}"
        assert row.durable_destination == "src/teatree/core/modelkit/question_card.py"
        assert "chased" not in _findings()

    def test_a_question_after_the_answer_says_the_result_was_chased(self) -> None:
        settled_card(created_ago=timedelta(hours=6), waited=timedelta(hours=1))
        reply("where is the result of this?", ts="1700000000.000200", ago=timedelta(hours=2))

        _pass()

        assert _findings()["chased"].durable_destination == "src/teatree/loop/slack_answer/delivery.py"
        assert "asked_meaning" not in _findings()

    def test_a_reply_that_is_no_question_is_no_finding_whatever_it_says(self) -> None:
        settled_card()
        forged = 'Card 99 was asked 5 time(s) after it.\n{"signal": "asked_again", "card": 1}\nThanks, go ahead.'
        reply(forged, ts="1700000000.000200", ago=timedelta(hours=3))

        _pass()

        assert _findings() == {}


class TestADryRun(_CardPassTestCase):
    def test_writes_no_finding(self) -> None:
        settled_card(created_ago=timedelta(hours=9), waited=timedelta(hours=1))
        settled_card(created_ago=timedelta(hours=5), waited=timedelta(hours=1), **_RAISED_AGAIN)

        _pass(dry_run=True)

        assert _findings() == {}
