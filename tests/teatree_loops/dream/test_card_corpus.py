"""Settled Slack cards are replay members: the factory's lines are context, a person's lines are the signal."""

from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase

from teatree.core.models import DeferredQuestion, DreamRunMarker
from teatree.core.models.operator_identity import OperatorIdentity
from teatree.loops.dream import card_corpus, engine, replay
from teatree.loops.dream.card_corpus import card_members
from teatree.loops.dream.engine import DistilledCluster, Distiller, DistillPolicy, DreamRunResult, run_consolidation
from teatree.loops.dream.replay import ConsolidationExtract, TranscriptMember, enumerate_members
from teatree.loops.dream.transcript_extract import decode_transcript_line, is_human_user_turn
from tests.teatree_loops.dream._cards import COLLEAGUE, STRANGER, factory_answer, register_people, reply, settled_card

_NO_PROJECTS = Path("/nonexistent-projects-dir")
_USER = '{"role": "user"} '


def _persons_lines(member_text: str) -> list[str]:
    decoded = (decode_transcript_line(line) for line in member_text.splitlines())
    return [line.removeprefix(_USER) for line in decoded if is_human_user_turn(line)]


class _RegisteredPeopleTestCase(TestCase):
    def setUp(self) -> None:
        super().setUp()
        register_people()


class TestACardIsOneMember(_RegisteredPeopleTestCase):
    def test_carries_the_question_the_settlement_and_the_replies_under_it(self) -> None:
        card = settled_card()
        reply("what does raising the limit change?", ts="1700000000.000200", ago=timedelta(hours=4))
        factory_answer("It lets a stuck retry run twice more.", ago=timedelta(hours=3, minutes=30))

        [member] = card_members(since=None)

        assert (str(member.path), member.kind) == (f"slack-card/{card.pk}", "slack_card")
        assert "Shall I raise the retry limit? Options: Yes, No." in member.text
        assert "what does raising the limit change?" in member.text
        assert "It lets a stuck retry run twice more." in member.text
        assert f"Card {card.pk} was settled by an admin after waiting 120 minutes." in member.text
        assert "Its answer was not applied." in member.text

    def test_only_a_persons_reply_is_a_user_line_and_the_factory_lines_are_the_assistant(self) -> None:
        settled_card()
        reply("what does raising the limit change?", ts="1700000000.000200", ago=timedelta(hours=4))
        factory_answer("It lets a stuck retry run twice more.", ago=timedelta(hours=3, minutes=30))

        [member] = card_members(since=None)

        assert _persons_lines(member.text) == ["what does raising the limit change?"]
        assert len(member.text.splitlines()) == 4

    def test_a_typed_answer_is_a_persons_line_and_a_picked_option_is_not(self) -> None:
        settled_card()
        settled_card(
            slack_ts="1700000001.000100", thread_ts="1700000001.000100", answer_text="only for the nightly jobs"
        )

        picked, typed = sorted(card_members(since=None), key=lambda member: member.mtime)

        assert _persons_lines(picked.text) == []
        assert _persons_lines(typed.text) == ["only for the nightly jobs"]

    def test_an_answer_the_policy_gave_is_never_a_persons_line(self) -> None:
        settled_card(answer_text="graduated default", resolved_via=DeferredQuestion.ResolvedVia.POLICY, options_json="")

        [member] = card_members(since=None)

        assert _persons_lines(member.text) == []
        assert "was settled by policy" in member.text

    def test_says_how_many_times_the_same_question_was_asked_before_and_after(self) -> None:
        settled_card(created_ago=timedelta(hours=9))
        middle = settled_card(
            slack_ts="1700000001.000100", thread_ts="1700000001.000100", created_ago=timedelta(hours=5)
        )
        settled_card(slack_ts="1700000002.000100", thread_ts="1700000002.000100", created_ago=timedelta(hours=1))

        members = {str(member.path): member for member in card_members(since=None)}

        assert "asked 1 time(s) before it and 1 time(s) after it" in members[f"slack-card/{middle.pk}"].text

    def test_does_not_count_the_same_question_asked_about_another_marker_chain_as_asked_again(self) -> None:
        settled_card(created_ago=timedelta(hours=9), dedupe_marker="factory-start:12")
        other = settled_card(
            slack_ts="1700000001.000100",
            thread_ts="1700000001.000100",
            created_ago=timedelta(hours=5),
            dedupe_marker="factory-start:13",
        )

        members = {str(member.path): member for member in card_members(since=None)}

        assert "time(s)" not in members[f"slack-card/{other.pk}"].text

    def test_counts_the_same_question_asked_again_down_its_marker_chain(self) -> None:
        first = settled_card(created_ago=timedelta(hours=9), dedupe_marker="factory-start:12")
        again = settled_card(
            slack_ts="1700000001.000100",
            thread_ts="1700000001.000100",
            created_ago=timedelta(hours=5),
            dedupe_marker=f"factory-start:12:{first.pk}",
        )

        members = {str(member.path): member for member in card_members(since=None)}

        assert "asked 1 time(s) before it and 0 time(s) after it" in members[f"slack-card/{again.pk}"].text


class TestOnlyRegisteredPeopleAreRead(_RegisteredPeopleTestCase):
    def test_a_reply_from_an_id_nobody_registered_is_not_read(self) -> None:
        settled_card()
        reply("also raise the memory limit", user_id=STRANGER, ts="1700000000.000200", ago=timedelta(hours=4))
        reply("and the disk limit", user_id=COLLEAGUE, ts="1700000000.000300", ago=timedelta(hours=4))

        [member] = card_members(since=None)

        assert _persons_lines(member.text) == ["and the disk limit"]

    def test_with_no_registered_person_nothing_is_read(self) -> None:
        OperatorIdentity.objects.all().delete()
        settled_card()

        with self.assertLogs(card_corpus.logger, level="WARNING") as logged:
            assert card_members(since=None) == []
        assert "no registered person id" in logged.output[0]


class TestAReplyBelongsToTheCardPostedBeforeIt(_RegisteredPeopleTestCase):
    def test_two_cards_in_one_thread_split_the_replies_at_the_second_card(self) -> None:
        first = settled_card(slack_ts="1700000000.000200", created_ago=timedelta(hours=9))
        second = settled_card(slack_ts="1700000000.000500", created_ago=timedelta(hours=5))
        reply("about the first card", ts="1700000000.000300", ago=timedelta(hours=8))
        reply("about the second card", ts="1700000000.000600", ago=timedelta(hours=4))

        members = {str(member.path): _persons_lines(member.text) for member in card_members(since=None)}

        assert members == {
            f"slack-card/{first.pk}": ["about the first card"],
            f"slack-card/{second.pk}": ["about the second card"],
        }


class TestTheWindow(_RegisteredPeopleTestCase):
    def test_a_card_past_the_retention_age_is_never_read_even_by_a_manual_since(self) -> None:
        old = settled_card(created_ago=timedelta(days=41), waited=timedelta(hours=1))

        assert card_members(since=None) == []
        assert card_members(since=old.created_at - timedelta(days=90)) == []

    def test_a_manual_since_reads_every_card_since_then_and_carries_no_mark(self) -> None:
        card = settled_card(created_ago=timedelta(days=2))

        [member] = card_members(since=card.created_at - timedelta(hours=1))

        assert str(member.path) == f"slack-card/{card.pk}"
        assert member.mark is None

    def test_a_manual_since_at_the_very_moment_a_card_was_settled_reads_that_card(self) -> None:
        card = settled_card()

        [member] = card_members(since=card.answered_at)

        assert str(member.path) == f"slack-card/{card.pk}"

    def test_past_the_card_cap_the_oldest_cards_are_read_and_the_newer_ones_wait_with_a_warning(self) -> None:
        cards = [
            settled_card(
                slack_ts=f"17000000{number:02d}.000100",
                thread_ts=f"17000000{number:02d}.000100",
                created_ago=timedelta(hours=9) - timedelta(minutes=number),
                waited=timedelta(minutes=1),
            )
            for number in range(3)
        ]

        with patch.object(card_corpus, "_MAX_CARDS", 2), self.assertLogs(card_corpus.logger, level="WARNING") as logged:
            members = card_members(since=None)

        assert sorted(str(member.path) for member in members) == sorted(f"slack-card/{card.pk}" for card in cards[:2])
        assert "hit its 2-card cap" in logged.output[0]

    def test_a_scheduled_read_carries_the_mark_and_reads_a_card_once_its_watermark_moved_past_it(self) -> None:
        card = settled_card()

        [member] = card_members(since=None)
        assert member.mark is not None
        assert member.mark.card_id == card.pk
        assert DreamRunMarker.objects.card_watermark() is None

        DreamRunMarker.objects.advance_card_watermark(member.mark.activity_at)
        assert card_members(since=None) == []

    def test_a_card_active_within_the_hour_waits_and_the_older_card_beside_it_is_read_first(self) -> None:
        old = settled_card(created_ago=timedelta(hours=9))
        recent = settled_card(
            "Shall I open the pull request now?",
            slack_ts="1700000001.000100",
            thread_ts="1700000001.000100",
            created_ago=timedelta(minutes=30),
            waited=timedelta(minutes=10),
        )

        [scheduled] = card_members(since=None)
        [manual] = card_members(since=old.created_at - timedelta(hours=1))
        assert (str(scheduled.path), str(manual.path)) == (f"slack-card/{old.pk}",) * 2
        assert scheduled.mark is not None
        DreamRunMarker.objects.advance_card_watermark(scheduled.mark.activity_at)
        assert card_members(since=None) == []

        DeferredQuestion.objects.filter(pk=recent.pk).update(
            created_at=recent.created_at - timedelta(hours=3), answered_at=recent.answered_at - timedelta(hours=3)
        )

        [later] = card_members(since=None)
        assert str(later.path) == f"slack-card/{recent.pk}"

    def test_a_reply_after_the_watermark_brings_back_a_card_settled_before_it(self) -> None:
        card = settled_card(created_ago=timedelta(hours=9))
        [first] = card_members(since=None)
        assert first.mark is not None
        DreamRunMarker.objects.advance_card_watermark(first.mark.activity_at)
        reply("where is the result?", ts="1700000000.000900", ago=timedelta(hours=2))

        [again] = card_members(since=None)

        assert str(again.path) == f"slack-card/{card.pk}"
        assert _persons_lines(again.text) == ["where is the result?"]


class TestEnumeration(_RegisteredPeopleTestCase):
    def test_the_card_source_is_what_carries_the_card_into_the_corpus(self) -> None:
        card = settled_card()

        members = enumerate_members(since=None, projects_dir=_NO_PROJECTS, task_output_roots=[])
        assert [str(member.path) for member in members] == [f"slack-card/{card.pk}"]

        with patch.object(replay, "_EXTRA_MEMBER_SOURCES", ()):
            assert enumerate_members(since=None, projects_dir=_NO_PROJECTS, task_output_roots=[]) == []


def _isolated_members(*, since: datetime | None) -> list[TranscriptMember]:
    return enumerate_members(since=since, projects_dir=_NO_PROJECTS, task_output_roots=[])


def _no_clusters(_extract: ConsolidationExtract) -> list[DistilledCluster]:
    return []


def _distiller_down(_extract: ConsolidationExtract) -> list[DistilledCluster]:
    msg = "the distiller is down"
    raise RuntimeError(msg)


class TestThePassMovesTheWatermark(_RegisteredPeopleTestCase):
    def _pass(self, distiller: Distiller, *, since: datetime | None = None) -> DreamRunResult:
        with patch.object(engine, "enumerate_members", side_effect=_isolated_members):
            return run_consolidation(overlay="", since=since, dry_run=False, distill=DistillPolicy(distiller))

    def test_only_a_pass_that_distilled_the_card_moves_it_and_the_next_pass_reads_nothing(self) -> None:
        settled_card()

        down = self._pass(_distiller_down)
        assert (down.failed_batches, DreamRunMarker.objects.card_watermark()) == (1, None)

        self._pass(_no_clusters)
        assert DreamRunMarker.objects.card_watermark() is not None
        assert self._pass(_no_clusters).members_replayed == 0

    def test_a_manual_since_distils_the_card_and_moves_nothing(self) -> None:
        card = settled_card()

        result = self._pass(_no_clusters, since=card.created_at - timedelta(hours=1))

        assert result.members_replayed == 1
        assert DreamRunMarker.objects.card_watermark() is None
