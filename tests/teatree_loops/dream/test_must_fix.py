"""A person turn that says they are tired, angry or repeating themselves becomes a must-fix row that points at it."""

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase

from teatree.core.models import ConsolidatedMemory
from teatree.hooks.verbatim_paste import CLEAN, scan_body
from teatree.loops.dream import engine
from teatree.loops.dream.engine import DistilledCluster, DistillPolicy, run_consolidation
from teatree.loops.dream.must_fix import MUST_FIX_DESTINATION, record_must_fix
from teatree.loops.dream.replay import ConsolidationExtract, TranscriptMember, WeightedSnippet
from teatree.loops.dream.slack_corpus import render_owner_turn
from teatree.loops.dream.transcript_extract import looks_like_owner_frustration

OWNER_WORDS = "I repeat, I told you three times: the order report lists colours and never article numbers."


def _extract(*lines: str) -> ConsolidationExtract:
    snippet = WeightedSnippet(path=Path("slack-dm/2026-11-17"), kind="slack_dm", weight=90, text="\n".join(lines))
    return ConsolidationExtract(snippets=(snippet,), unsignalled=())


def _no_clusters(_extract: ConsolidationExtract) -> list[DistilledCluster]:
    return []


class TestAnOwnerTurnThatSaysHeRepeatsHimself(TestCase):
    def test_becomes_a_must_fix_row_in_the_factorys_words_citing_the_source_by_id(self) -> None:
        recorded = record_must_fix(_extract(f'{{"role": "user"}} {OWNER_WORDS}'), overlay="")

        row = ConsolidatedMemory.objects.get()
        assert recorded == 1
        assert row.rule == (
            "MUST-FIX: a person had to repeat a correction or showed frustration in direct messages of 2026-11-17; "
            "the fix removes that repeat."
        )
        assert row.verified_citation == "direct messages of 2026-11-17"
        assert (
            scan_body(f"{row.rule} {row.verified_citation}", operator_messages=[OWNER_WORDS], prose_run_words=8).outcome
            == CLEAN
        )
        assert row.durable_destination == MUST_FIX_DESTINATION
        assert row.status == ConsolidatedMemory.Status.VERIFIED

    def test_is_recorded_even_when_it_opens_with_a_negation(self) -> None:
        record_must_fix(_extract('{"role": "user"} Don\'t make me say it again'), overlay="")

        assert ConsolidatedMemory.objects.count() == 1

    def test_said_twice_is_one_row(self) -> None:
        line = f'{{"role": "user"}} {OWNER_WORDS}'

        record_must_fix(_extract(line, line), overlay="")

        assert ConsolidatedMemory.objects.count() == 1

    def test_an_assistant_turn_a_dispatch_brief_and_a_plain_ask_record_nothing(self) -> None:
        extract = _extract(
            f'{{"role": "assistant"}} {OWNER_WORDS}',
            '{"role": "user"} you are the coder. I told you again to run the tests.',
            '{"role": "user"} please open the pull request',
        )

        assert record_must_fix(extract, overlay="") == 0
        assert ConsolidatedMemory.objects.count() == 0

    def test_is_recognised_in_a_slack_turn(self) -> None:
        turn = render_owner_turn(OWNER_WORDS, received_at=datetime(2026, 11, 17, tzinfo=UTC), thread_ts="1")

        assert looks_like_owner_frustration(turn)


class TestThePassPromotesIt(TestCase):
    def _pass(self, *, dry_run: bool) -> None:
        turn = render_owner_turn(OWNER_WORDS, received_at=datetime(2026, 11, 17, tzinfo=UTC), thread_ts="1")
        member = TranscriptMember(path=Path("slack-dm/2026-11-17"), kind="slack_dm", text=turn)
        with patch.object(engine, "enumerate_members", return_value=[member]):
            run_consolidation(overlay="", since=None, dry_run=dry_run, distill=DistillPolicy(_no_clusters))

    def test_a_pass_records_the_must_fix_row_without_the_distiller(self) -> None:
        self._pass(dry_run=False)

        [row] = ConsolidatedMemory.objects.all()
        assert row.rule.startswith("MUST-FIX: a person had to repeat a correction")
        assert OWNER_WORDS not in row.rule

    def test_a_dry_run_writes_nothing(self) -> None:
        self._pass(dry_run=True)

        assert ConsolidatedMemory.objects.count() == 0
