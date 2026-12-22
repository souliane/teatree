"""Tests for the dream distillation engine SEAM."""

import json
import os
import tempfile
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch

import pytest
from django.test import TestCase, TransactionTestCase

from teatree.core.models import ConsolidatedMemory, DreamRunMarker
from teatree.hooks.verbatim_paste import CLEAN, Verdict, scan_body
from teatree.loops.dream import distill, engine, replay, sdk_distiller
from teatree.loops.dream.engine import (
    DistilledCluster,
    DistillEmptyReason,
    DistillPolicy,
    DistillResult,
    DreamRunResult,
    WriteOutcome,
    check_grounding,
    normalize_ws,
    run_consolidation,
    write_clusters,
)
from teatree.loops.dream.eval_proposer import EvalProposalRequest, ProposedEval
from teatree.loops.dream.replay import (
    ConsolidationExtract,
    TranscriptMember,
    WeightedSnippet,
    build_extract,
    enumerate_members,
)


class DreamRunResultTestCase(TestCase):
    def test_result_is_typed_and_frozen(self) -> None:
        result = DreamRunResult(clusters_recorded=0, members_replayed=0, dry_run=True)
        assert result.dry_run is True
        assert result.clusters_recorded == 0
        assert result.members_replayed == 0


#: Any two distinct values — the assertion is that the cursor did not move.
_SEEDED_CURSOR = 3
_ADVANCED_CURSOR = 7


def _no_clusters(_extract: ConsolidationExtract) -> list[DistilledCluster]:
    return []


class RunConsolidationSeamTestCase(TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_returns_dream_run_result(self) -> None:
        result = run_consolidation(overlay="", since=None, dry_run=False, distill=DistillPolicy(_no_clusters))
        assert isinstance(result, DreamRunResult)

    def test_dry_run_writes_no_consolidated_memory_rows(self) -> None:
        run_consolidation(overlay="", since=None, dry_run=True, distill=DistillPolicy(_no_clusters))
        assert ConsolidatedMemory.objects.count() == 0

    def test_dry_run_result_flags_dry_run(self) -> None:
        result = run_consolidation(overlay="", since=None, dry_run=True, distill=DistillPolicy(_no_clusters))
        assert result.dry_run is True

    def test_no_clusters_distiller_writes_no_rows(self) -> None:
        run_consolidation(overlay="", since=None, dry_run=False, distill=DistillPolicy(_no_clusters))
        assert ConsolidatedMemory.objects.count() == 0

    def _oversized_members(self, count: int) -> list[TranscriptMember]:
        members = [TranscriptMember(path=self.tmp / f"feedback_{i}.md", kind="memory") for i in range(count)]
        for member in members:
            member.path.write_text("x" * 1_000_000)
        return members

    def test_corpus_beyond_the_prompt_budget_is_distilled_not_discarded(self) -> None:
        # A corpus many times the prompt budget used to be clipped down to one call's
        # worth and the rest dropped for good. It is batched across calls instead.
        members = self._oversized_members(50)
        with patch.object(engine, "enumerate_members", return_value=members):
            result = run_consolidation(overlay="", since=None, dry_run=True, distill=DistillPolicy(_no_clusters))
        assert result.snippets_distilled == len(members)
        assert result.deferred_members == 0

    def test_batch_cap_defers_the_remainder_and_warns(self) -> None:
        members = self._oversized_members(50)
        with (
            patch.object(engine, "enumerate_members", return_value=members),
            patch.dict(os.environ, {"T3_DREAM_MAX_DISTILL_BATCHES": "2"}),
            self.assertLogs("teatree.loops.dream.engine", level="WARNING") as logs,
        ):
            result = run_consolidation(overlay="", since=None, dry_run=True, distill=DistillPolicy(_no_clusters))
        assert result.deferred_members > 0
        assert any("DEFERRED" in line for line in logs.output)

    def test_corpus_inside_the_budget_defers_nothing(self) -> None:
        members = [TranscriptMember(path=self.tmp / "feedback_a.md", kind="memory")]
        members[0].path.write_text("BINDING: short lesson")
        with patch.object(engine, "enumerate_members", return_value=members):
            result = run_consolidation(overlay="", since=None, dry_run=True, distill=DistillPolicy(_no_clusters))
        assert result.deferred_members == 0

    def test_injected_distiller_receives_extract(self) -> None:
        seen: list[ConsolidationExtract] = []

        def _spy(extract: ConsolidationExtract) -> list[DistilledCluster]:
            seen.append(extract)
            return []

        with tempfile.TemporaryDirectory() as tmp:
            member = _write_member(Path(tmp))
            with patch.object(engine, "enumerate_members", return_value=[member]):
                run_consolidation(overlay="", since=None, dry_run=False, distill=DistillPolicy(_spy))
        assert len(seen) == 1
        assert isinstance(seen[0], ConsolidationExtract)

    def test_result_carries_the_extract_and_distilled_count(self) -> None:
        # D1c: the result carries the bounded extract it built (so the command can
        # reuse it for the compliance/automatable-ask phases) and the honest
        # snippets_distilled count.
        with tempfile.TemporaryDirectory() as tmp:
            member = _write_member(Path(tmp))
            with patch.object(engine, "enumerate_members", return_value=[member]):
                result = run_consolidation(overlay="", since=None, dry_run=False, distill=DistillPolicy(_no_clusters))
        assert result.extract is not None
        assert result.snippets_distilled == len(result.extract.snippets)
        assert result.snippets_distilled >= 1
        assert result.clusters_rejected == 0

    def test_result_counts_ungrounded_clusters_rejected(self) -> None:
        # D1c: an ungrounded distiller cluster is rejected by the ledger guard and the
        # count flows through to the result (surfaced in the command summary).
        def _ungrounded(extract: ConsolidationExtract) -> list[DistilledCluster]:
            snippet = extract.snippets[0]
            return [
                DistilledCluster(
                    cluster_key="x",
                    rule="an ungrounded rule",
                    source_files=[str(snippet.path)],
                    is_binding=False,
                    verified_citation="a quote absent from every cited snippet",
                    durable_destination="",
                )
            ]

        with tempfile.TemporaryDirectory() as tmp:
            member = _write_member(Path(tmp))
            with patch.object(engine, "enumerate_members", return_value=[member]):
                result = run_consolidation(overlay="", since=None, dry_run=False, distill=DistillPolicy(_ungrounded))
        assert result.clusters_recorded == 0
        assert result.clusters_rejected == 1


_CITATION = "pushed without running the gate, CI went red"


def _cluster_for(member: TranscriptMember, *, key: str = "k1", binding: bool = False) -> DistilledCluster:
    return DistilledCluster(
        cluster_key=key,
        rule="Run the gate before pushing.",
        source_files=[str(member.path)],
        is_binding=binding,
        verified_citation=_CITATION,
        durable_destination="feedback/run_gate.md",
    )


def _write_member(
    tmp_path: Path,
    name: str = "feedback_x.md",
    body: str = f"BINDING: run the gate — {_CITATION}",
) -> TranscriptMember:
    f = tmp_path / name
    f.write_text(body)
    return TranscriptMember(path=f, kind="memory")


def _extract_of(*members: TranscriptMember) -> ConsolidationExtract:
    return build_extract(list(members))


class WriteClustersTestCase(TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_writes_one_row_per_valid_cluster(self) -> None:
        member = _write_member(self.tmp)
        outcome = write_clusters([_cluster_for(member)], _extract_of(member), dry_run=False)
        assert outcome == WriteOutcome(written=1, rejected=0)
        row = ConsolidatedMemory.objects.get(cluster_key="k1")
        assert row.rule == "Run the gate before pushing."
        assert row.source_files == [str(member.path)]
        assert row.is_binding is False

    def test_idempotent_rerun_writes_no_duplicate(self) -> None:
        member = _write_member(self.tmp)
        write_clusters([_cluster_for(member)], _extract_of(member), dry_run=False)
        write_clusters([_cluster_for(member)], _extract_of(member), dry_run=False)
        assert ConsolidatedMemory.objects.filter(cluster_key="k1").count() == 1

    def test_different_llm_slugs_same_members_upsert_to_one_row(self) -> None:
        # The distiller emits DIFFERENT slugs across two runs for the SAME
        # member set. With a DETERMINISTIC cluster_key (sha256 over the members) the
        # second run UPSERTS the existing row instead of creating a duplicate.
        member = _write_member(self.tmp)
        extract = _extract_of(member)
        payload_a = (
            f'[{{"cluster_key":"slug-run-1","rule":"Run the gate before pushing.",'
            f'"source_files":["{member.path}"],"is_binding":false,'
            f'"verified_citation":"{_CITATION}","durable_destination":"feedback/run_gate.md"}}]'
        )
        payload_b = payload_a.replace("slug-run-1", "a-completely-different-slug-run-2")
        with patch.object(sdk_distiller, "_run_distiller_turn", return_value=payload_a):
            clusters_a = sdk_distiller.sdk_distiller(extract)
        with patch.object(sdk_distiller, "_run_distiller_turn", return_value=payload_b):
            clusters_b = sdk_distiller.sdk_distiller(extract)

        write_clusters(clusters_a, extract, dry_run=False)
        write_clusters(clusters_b, extract, dry_run=False)
        # ONE row — the reworded slug did not fork a duplicate.
        assert ConsolidatedMemory.objects.count() == 1

    def test_rejects_cluster_with_empty_source_files(self) -> None:
        member = _write_member(self.tmp)
        bad = DistilledCluster(
            cluster_key="bad",
            rule="hallucinated",
            source_files=[],
            is_binding=False,
            verified_citation=_CITATION,
            durable_destination="",
        )
        outcome = write_clusters([bad], _extract_of(member), dry_run=False)
        assert outcome == WriteOutcome(written=0, rejected=1)
        assert not ConsolidatedMemory.objects.filter(cluster_key="bad").exists()

    def test_rejects_cluster_citing_unknown_path(self) -> None:
        member = _write_member(self.tmp)
        bad = DistilledCluster(
            cluster_key="bad",
            rule="hallucinated",
            source_files=["/nope/not-a-member.md"],
            is_binding=False,
            verified_citation=_CITATION,
            durable_destination="",
        )
        outcome = write_clusters([bad], _extract_of(member), dry_run=False)
        assert outcome == WriteOutcome(written=0, rejected=1)
        assert not ConsolidatedMemory.objects.filter(cluster_key="bad").exists()

    def test_rejects_cluster_with_blank_citation(self) -> None:
        member = _write_member(self.tmp)
        bad = DistilledCluster(
            cluster_key="bad",
            rule="rule",
            source_files=[str(member.path)],
            is_binding=False,
            verified_citation="   ",
            durable_destination="",
        )
        outcome = write_clusters([bad], _extract_of(member), dry_run=False)
        assert outcome == WriteOutcome(written=0, rejected=1)
        assert not ConsolidatedMemory.objects.filter(cluster_key="bad").exists()

    def test_rejects_real_path_with_invented_quote(self) -> None:
        member = _write_member(self.tmp)
        bad = DistilledCluster(
            cluster_key="bad",
            rule="rule",
            source_files=[str(member.path)],
            is_binding=False,
            verified_citation="a mistake that never appears in the snippet text",
            durable_destination="",
        )
        outcome = write_clusters([bad], _extract_of(member), dry_run=False)
        assert outcome == WriteOutcome(written=0, rejected=1)
        assert not ConsolidatedMemory.objects.filter(cluster_key="bad").exists()

    def test_accepts_citation_with_differing_whitespace(self) -> None:
        member = self._member_with_body("feedback_ws.md", f"line one\n  {_CITATION}\n  trailing")
        spaced = DistilledCluster(
            cluster_key="ws",
            rule="rule",
            source_files=[str(member.path)],
            is_binding=False,
            verified_citation=f"  {_CITATION}  ",
            durable_destination="",
        )
        outcome = write_clusters([spaced], _extract_of(member), dry_run=False)
        assert outcome == WriteOutcome(written=1, rejected=0)

    def test_dry_run_writes_nothing(self) -> None:
        member = _write_member(self.tmp)
        outcome = write_clusters([_cluster_for(member)], _extract_of(member), dry_run=True)
        assert outcome == WriteOutcome(written=1, rejected=0)
        assert ConsolidatedMemory.objects.count() == 0

    def test_write_outcome_counts_and_warns_on_rejected_cluster(self) -> None:
        # D1c: a grounded cluster is written; an ungrounded one is counted as rejected
        # AND logged at WARNING (silently dropped before), so an ungrounded distiller
        # batch is surfaced rather than swallowed.
        member = _write_member(self.tmp)
        good = _cluster_for(member)
        bad = DistilledCluster(
            cluster_key="bad",
            rule="an invented rule with no grounding",
            source_files=[str(member.path)],
            is_binding=False,
            verified_citation="a quote that never appears in the snippet text at all",
            durable_destination="",
        )
        with self.assertLogs("teatree.loops.dream.engine", level="WARNING") as logs:
            outcome = write_clusters([good, bad], _extract_of(member), dry_run=False)
        assert outcome == WriteOutcome(written=1, rejected=1)
        assert any("ungrounded cluster" in line for line in logs.output)

    def test_max_member_weight_is_the_cited_snippet_weight(self) -> None:
        member = _write_member(self.tmp)
        write_clusters([_cluster_for(member)], _extract_of(member), dry_run=False)
        row = ConsolidatedMemory.objects.get(cluster_key="k1")
        assert row.max_member_weight > 0

    def test_binding_row_rule_never_destructively_overwritten(self) -> None:
        member = _write_member(self.tmp)
        write_clusters([_cluster_for(member, binding=True)], _extract_of(member), dry_run=False)
        row = ConsolidatedMemory.objects.get(cluster_key="k1")
        assert row.is_binding is True
        original_rule = row.rule

        mutated = DistilledCluster(
            cluster_key="k1",
            rule="a totally different overwriting rule",
            source_files=[str(member.path)],
            is_binding=True,
            verified_citation=_CITATION,
            durable_destination="",
        )
        write_clusters([mutated], _extract_of(member), dry_run=False)
        row.refresh_from_db()
        assert row.rule == original_rule

    def test_persists_durable_destination_on_create(self) -> None:
        member = self._member_with_body("feedback_dd.md", f"line\n{_CITATION}\n")
        cluster = DistilledCluster(
            cluster_key="dd",
            rule="rule",
            source_files=[str(member.path)],
            is_binding=False,
            verified_citation=_CITATION,
            durable_destination="src/teatree/loops/dream/engine.py",
        )
        write_clusters([cluster], _extract_of(member), dry_run=False)
        row = ConsolidatedMemory.objects.get(cluster_key="dd")
        assert row.durable_destination == "src/teatree/loops/dream/engine.py"

    def test_rerun_updates_durable_destination_on_binding_row(self) -> None:
        member = self._member_with_body("feedback_ddb.md", f"line\n{_CITATION}\n")
        first = DistilledCluster(
            cluster_key="ddb",
            rule="rule",
            source_files=[str(member.path)],
            is_binding=True,
            verified_citation=_CITATION,
            durable_destination="",
        )
        write_clusters([first], _extract_of(member), dry_run=False)
        refreshed = DistilledCluster(
            cluster_key="ddb",
            rule="rule",
            source_files=[str(member.path)],
            is_binding=True,
            verified_citation=_CITATION,
            durable_destination="skills/code/SKILL.md",
        )
        write_clusters([refreshed], _extract_of(member), dry_run=False)
        row = ConsolidatedMemory.objects.get(cluster_key="ddb")
        assert row.is_binding is True
        assert row.durable_destination == "skills/code/SKILL.md"

    def test_core_destination_makes_triage_return_core_gap(self) -> None:
        from teatree.loops.dream.promote_memory import MemoryDisposition, triage_disposition

        member = self._member_with_body("feedback_core.md", f"line\n{_CITATION}\n")
        cluster = DistilledCluster(
            cluster_key="core",
            rule="A generic teatree workflow gap.",
            source_files=[str(member.path)],
            is_binding=False,
            verified_citation=_CITATION,
            durable_destination="src/teatree/loops/dream/promote_memory.py",
        )
        write_clusters([cluster], _extract_of(member), dry_run=False)
        row = ConsolidatedMemory.objects.get(cluster_key="core")
        assert triage_disposition(row) is MemoryDisposition.CORE_GAP

    def test_rerun_refreshes_rule_for_non_binding(self) -> None:
        member = _write_member(self.tmp)
        write_clusters([_cluster_for(member)], _extract_of(member), dry_run=False)
        refreshed = DistilledCluster(
            cluster_key="k1",
            rule="A sharper restatement of the same lesson.",
            source_files=[str(member.path)],
            is_binding=False,
            verified_citation=_CITATION,
            durable_destination="",
        )
        write_clusters([refreshed], _extract_of(member), dry_run=False)
        row = ConsolidatedMemory.objects.get(cluster_key="k1")
        assert row.rule == "A sharper restatement of the same lesson."

    def test_rerun_updates_member_count_for_non_binding(self) -> None:
        member = _write_member(self.tmp)
        member2 = _write_member(self.tmp, name="feedback_y.md")
        first = DistilledCluster(
            cluster_key="k1",
            rule="rule",
            source_files=[str(member.path)],
            is_binding=False,
            verified_citation=_CITATION,
            durable_destination="",
        )
        write_clusters([first], _extract_of(member, member2), dry_run=False)
        grown = DistilledCluster(
            cluster_key="k1",
            rule="rule",
            source_files=[str(member.path), str(member2.path)],
            is_binding=False,
            verified_citation=_CITATION,
            durable_destination="",
        )
        write_clusters([grown], _extract_of(member, member2), dry_run=False)
        row = ConsolidatedMemory.objects.get(cluster_key="k1")
        assert row.member_count == 2
        assert sorted(row.source_files) == sorted([str(member.path), str(member2.path)])

    def _member_with_body(self, name: str, body: str) -> TranscriptMember:
        f = self.tmp / name
        f.write_text(body)
        return TranscriptMember(path=f, kind="memory")


class LedgerLadderWiringTestCase(TestCase):
    """The ledger rungs the pass itself drives — a row never stops at CANDIDATE."""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_a_grounded_cluster_is_recorded_verified_citing_its_source_by_id_not_by_text(self) -> None:
        member = _write_member(self.tmp)

        write_clusters([_cluster_for(member)], _extract_of(member), dry_run=False)

        row = ConsolidatedMemory.objects.get(cluster_key="k1")
        assert row.status == ConsolidatedMemory.Status.VERIFIED
        assert row.verified_citation == "feedback_x"

    def test_a_wider_re_cluster_supersedes_the_row_it_covers(self) -> None:
        narrow = _write_member(self.tmp, name="feedback_narrow.md")
        write_clusters([_cluster_for(narrow)], _extract_of(narrow), dry_run=False)

        wider = _write_member(self.tmp, name="feedback_wider.md")
        cluster = DistilledCluster(
            cluster_key="k2",
            rule="Run the gate before pushing.",
            source_files=[str(narrow.path), str(wider.path)],
            is_binding=False,
            verified_citation=_CITATION,
            durable_destination="feedback/run_gate.md",
        )
        write_clusters([cluster], _extract_of(narrow, wider), dry_run=False)

        superseded = ConsolidatedMemory.objects.get(cluster_key="k1")
        assert superseded.status == ConsolidatedMemory.Status.SUPERSEDED
        assert superseded.superseded_by_id == ConsolidatedMemory.objects.get(cluster_key="k2").pk

    def test_an_unrelated_cluster_supersedes_nothing(self) -> None:
        first = _write_member(self.tmp, name="feedback_first.md")
        write_clusters([_cluster_for(first)], _extract_of(first), dry_run=False)

        other = _write_member(self.tmp, name="feedback_other.md")
        write_clusters([_cluster_for(other, key="k2")], _extract_of(other), dry_run=False)

        assert ConsolidatedMemory.objects.get(cluster_key="k1").status == ConsolidatedMemory.Status.VERIFIED


class BuildExtractTestCase(TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _member(self, name: str, body: str, kind: str = "memory") -> TranscriptMember:
        f = self.tmp / name
        f.write_text(body)
        return TranscriptMember(path=f, kind=kind)

    def test_returns_consolidation_extract(self) -> None:
        member = self._member("feedback_a.md", "BINDING: do the thing")
        extract = build_extract([member])
        assert isinstance(extract, ConsolidationExtract)

    def test_binding_feedback_outranks_other(self) -> None:
        feedback = self._member("feedback_x.md", "BINDING: never push red")
        other = self._member("reference_y.md", "some neutral note")
        extract = build_extract([other, feedback])
        weights = {Path(s.path).name: s.weight for s in extract.snippets}
        assert weights["feedback_x.md"] > weights["reference_y.md"]

    def test_snippets_ranked_highest_weight_first(self) -> None:
        feedback = self._member("feedback_x.md", "BINDING: never push red")
        other = self._member("reference_y.md", "some neutral note")
        extract = build_extract([other, feedback])
        weights = [s.weight for s in extract.snippets]
        assert weights == sorted(weights, reverse=True)

    def test_raw_transcript_bulk_excluded_only_high_signal_lines(self) -> None:
        bulk = "\n".join(f'{{"type":"assistant","text":"chatter line {i}"}}' for i in range(200))
        signal = '{"type":"user","text":"TEATREE GATE BLOCK: pushed without running the gate"}'
        member = self._member("session.jsonl", bulk + "\n" + signal, kind="main")
        extract = build_extract([member])
        joined = "\n".join(s.text for s in extract.snippets)
        assert "TEATREE GATE BLOCK" in joined
        assert "chatter line 100" not in joined

    def test_each_member_is_bounded_but_the_corpus_is_not(self) -> None:
        # The per-member caps still bound what one file contributes; what is gone is the
        # corpus-wide ceiling that dropped every member past the first prompt's worth.
        members = [self._member(f"feedback_{i}.md", "x" * 1_000_000) for i in range(50)]
        extract = build_extract(members)
        assert {len(s.text) for s in extract.snippets} == {replay._PER_SNIPPET_CHARS}
        assert len(extract.snippets) == len(members)

    def test_keeps_user_correction_prose_with_no_signal_keyword(self) -> None:
        chatter = "\n".join(f'{{"type":"assistant","text":"chatter {i}"}}' for i in range(50))
        correction = '{"type":"user","text":"I told you again — do not build a new banner, stop"}'
        member = self._member("session.jsonl", chatter + "\n" + correction, kind="main")
        extract = build_extract([member])
        joined = "\n".join(s.text for s in extract.snippets)
        assert "told you again" in joined
        assert "chatter 25" not in joined

    def test_keeps_repeated_near_identical_user_turn(self) -> None:
        repeated = "the widget console authoring UI is still missing from the deliverable"
        lines = [f'{{"type":"user","text":"{repeated}"}}' for _ in range(3)]
        lines.append('{"type":"assistant","text":"some neutral response with no cue"}')
        member = self._member("session.jsonl", "\n".join(lines), kind="main")
        extract = build_extract([member])
        joined = "\n".join(s.text for s in extract.snippets)
        assert repeated in joined

    def test_neutral_transcript_chatter_is_still_excluded(self) -> None:
        neutral = "\n".join(f'{{"type":"assistant","text":"computed result row {i}"}}' for i in range(40))
        member = self._member("session.jsonl", neutral, kind="main")
        extract = build_extract([member])
        joined = "\n".join(s.text for s in extract.snippets)
        assert "computed result row" not in joined

    def test_keeps_substantive_learning_prose_with_no_signal_keyword(self) -> None:
        # The day's richest drift is a declarative finding carrying no literal
        # signal token and no correction/ask cue. The keyword gate starved it before,
        # so a plain pass distilled 0 clusters from a corpus full of real learnings.
        chatter = "\n".join(f'{{"type":"assistant","text":"computed result row {i}"}}' for i in range(50))
        learning = '{"type":"assistant","text":"root caused the empty owner crash to a missing tenant filter"}'
        member = self._member("session.jsonl", chatter + "\n" + learning, kind="main")
        extract = build_extract([member])
        joined = "\n".join(s.text for s in extract.snippets)
        assert "root caused the empty owner crash" in joined
        assert "computed result row 25" not in joined

    def test_transcript_floor_survives_high_weight_memory_flood(self) -> None:
        flood = [self._member(f"feedback_{i}.md", "BINDING: " + ("x" * 50_000)) for i in range(20)]
        correction = '{"type":"user","text":"why did you do this again? do not, stop, I told you"}'
        transcript = self._member("session.jsonl", correction, kind="main")
        extract = build_extract([*flood, transcript])
        transcript_paths = {str(s.path) for s in extract.snippets if s.kind != "memory"}
        assert str(transcript.path) in transcript_paths

    def test_floor_keeps_multiple_transcripts_under_memory_flood(self) -> None:
        flood = [self._member(f"feedback_{i}.md", "BINDING: " + ("x" * 40_000)) for i in range(20)]
        transcripts = [
            self._member(
                f"session_{i}.jsonl",
                '{"type":"user","text":"stop — do not do that again, I told you not to"}',
                kind="main",
            )
            for i in range(5)
        ]
        extract = build_extract([*flood, *transcripts])
        kept_transcripts = {str(s.path) for s in extract.snippets if s.kind != "memory"}
        assert len(kept_transcripts) == 5

    def test_memory_floor_survives_task_output_flood(self) -> None:
        # RED before D1a/D1b: a task_output that merely QUOTES "BINDING" scored the
        # full BINDING floor (100) and — with no memory floor — flooded the whole
        # ceiling, starving the curated memory out of the prompt entirely (the pass
        # then distilled 0 real clusters). The memory floor + kind-aware weighting
        # guarantee the durable doctrine survives a night of large task outputs.
        memory = self._member("feedback_rule.md", "a durable feedback lesson about pushing the gate")
        flood = [self._member(f"task_{i}.output", "BINDING: " + ("x" * 8_000), kind="task_output") for i in range(20)]
        extract = build_extract([*flood, memory])
        kept_memories = {str(s.path) for s in extract.snippets if s.kind == "memory"}
        assert str(memory.path) in kept_memories

    def test_binding_quoting_transcript_does_not_outrank_memory(self) -> None:
        # RED before D1a: a transcript that only QUOTES a BINDING rule scored the full
        # BINDING floor (100) and OUTRANKED the feedback memory (90) that actually owns
        # the rule. Kind-aware weighting reserves the BINDING/feedback floors for curated
        # memory, so a quoting transcript can never tie or outrank the memory.
        memory = self._member("feedback_rule.md", "a durable feedback lesson", kind="memory")
        transcript = self._member("task_quote.output", "BINDING: never push to a red branch", kind="task_output")
        extract = build_extract([transcript, memory])
        weights = {s.kind: s.weight for s in extract.snippets}
        assert weights["memory"] >= weights["task_output"]


class CorrectionProseProducesGroundedClusterTestCase(TestCase):
    """A transcript carrying only correction prose still reaches the distiller and grounds."""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_correction_only_transcript_yields_a_grounded_cluster(self) -> None:
        body = '{"type":"user","text":"I told you again — do not build a new banner, stop"}'
        member = TranscriptMember(path=self.tmp / "session.jsonl", kind="main")
        member.path.write_text(body)

        def _distill(extract: ConsolidationExtract) -> list[DistilledCluster]:
            snippet = extract.snippets[0]
            return [
                DistilledCluster(
                    cluster_key="correction",
                    rule="Do not rebuild what the user told you not to.",
                    source_files=[str(snippet.path)],
                    is_binding=True,
                    verified_citation="do not build a new banner",
                    durable_destination="",
                )
            ]

        with patch.object(engine, "enumerate_members", return_value=[member]):
            run_consolidation(overlay="", since=None, dry_run=False, distill=DistillPolicy(_distill))

        assert ConsolidatedMemory.objects.filter(cluster_key="correction").count() == 1

    def test_substantive_learning_only_transcript_yields_a_grounded_cluster(self) -> None:
        # A transcript whose only substance is a declarative learning (no
        # signal token, no correction/ask cue) must still reach the distiller and
        # ground a cluster. RED before the fix: the keyword gate dropped the line, the
        # extract was empty, the distiller was never called, 0 rows were written.
        chatter = "\n".join(f'{{"type":"assistant","text":"computed result row {i}"}}' for i in range(30))
        finding = '{"type":"assistant","text":"root caused the empty owner crash to a missing tenant filter"}'
        member = TranscriptMember(path=self.tmp / "session.jsonl", kind="main")
        member.path.write_text(chatter + "\n" + finding)

        def _distill(extract: ConsolidationExtract) -> list[DistilledCluster]:
            snippet = extract.snippets[0]
            return [
                DistilledCluster(
                    cluster_key="learning",
                    rule="Guard resolve_owner against a missing tenant filter.",
                    source_files=[str(snippet.path)],
                    is_binding=False,
                    verified_citation="root caused the empty owner crash to a missing tenant filter",
                    durable_destination="",
                )
            ]

        with patch.object(engine, "enumerate_members", return_value=[member]):
            run_consolidation(overlay="", since=None, dry_run=False, distill=DistillPolicy(_distill))

        assert ConsolidatedMemory.objects.filter(cluster_key="learning").count() == 1


class EscapedJsonlCitationGroundsTestCase(TestCase):
    r"""A citation of a real .jsonl turn grounds once transcript content is decoded.

    A raw session ``.jsonl`` line JSON-escapes its content — an em-dash is ``\u2014``,
    an inner quote is ``\"``, a newline is ``\n``. The distiller reads the DECODED
    human text and quotes it verbatim, so before the extract shared that one decoded
    form the decoded citation was never a substring of the escaped snippet and every
    transcript-cited cluster was rejected as ungrounded. These tests pin the decoded
    representation AND prove the anti-hallucination substring gate still has teeth.
    """

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    @staticmethod
    def _realistic_session_jsonl() -> str:
        """A byte-for-byte realistic session transcript: content is JSON-escaped."""
        return "\n".join(
            json.dumps(obj)
            for obj in (
                {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "noise"}]}},
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": 'stop — do not build a new "banner" again\nI told you not to',
                    },
                },
            )
        )

    def _member(self) -> TranscriptMember:
        path = self.tmp / "session.jsonl"
        path.write_text(self._realistic_session_jsonl())
        return TranscriptMember(path=path, kind="main")

    def test_fixture_is_genuinely_escaped_on_disk(self) -> None:
        # Guards the test itself: if the fixture stopped escaping, the bug it
        # reproduces would silently vanish and the grounding assertion would be vacuous.
        on_disk = (self._member()).path.read_text()
        assert "\\u2014" in on_disk
        assert '\\"banner\\"' in on_disk

    def test_snippet_text_is_decoded_not_escaped(self) -> None:
        extract = build_extract([self._member()])
        joined = "\n".join(s.text for s in extract.snippets)
        assert "—" in joined
        assert '"banner"' in joined
        assert "\\u2014" not in joined
        assert '\\"' not in joined

    def test_decoded_citation_grounds(self) -> None:
        # RED before the fix: the decoded quote is not a substring of the escaped
        # snippet, so the ledger rejected the cluster and recorded nothing.
        member = self._member()

        def _distill(extract: ConsolidationExtract) -> list[DistilledCluster]:
            snippet = extract.snippets[0]
            return [
                DistilledCluster(
                    cluster_key="grounded",
                    rule="Do not rebuild what the user told you not to.",
                    source_files=[str(snippet.path)],
                    is_binding=True,
                    verified_citation='do not build a new "banner" again I told you not to',
                    durable_destination="",
                )
            ]

        with patch.object(engine, "enumerate_members", return_value=[member]):
            run_consolidation(overlay="", since=None, dry_run=False, distill=DistillPolicy(_distill))

        assert ConsolidatedMemory.objects.filter(cluster_key="grounded").count() == 1

    def test_hallucinated_citation_is_still_rejected(self) -> None:
        # The gate MUST keep its teeth: an invented quote that never appears in the
        # decoded transcript is rejected, not recorded.
        member = self._member()

        def _distill(extract: ConsolidationExtract) -> list[DistilledCluster]:
            snippet = extract.snippets[0]
            return [
                DistilledCluster(
                    cluster_key="hallucinated",
                    rule="A rule the transcript never supports.",
                    source_files=[str(snippet.path)],
                    is_binding=False,
                    verified_citation="the user demanded a full rewrite of the auth layer",
                    durable_destination="",
                )
            ]

        with patch.object(engine, "enumerate_members", return_value=[member]):
            result = run_consolidation(overlay="", since=None, dry_run=False, distill=DistillPolicy(_distill))

        assert result.clusters_recorded == 0
        assert result.clusters_rejected == 1
        assert ConsolidatedMemory.objects.filter(cluster_key="hallucinated").count() == 0


class GroundingPunctuationFoldTestCase(TestCase):
    """The grounding substring test folds smart/straight punctuation symmetrically.

    A decoded transcript may carry a straight quote where the model's citation used a
    curly one (or the reverse). Folding both operands to one canonical form keeps a
    genuine citation grounded while remaining a strict substring test — an invented
    quote is still rejected.
    """

    _SNIPPET: ClassVar[dict[str, str]] = {
        "/s.jsonl": normalize_ws('{"role": "user"} do not ship the "beta" build tonight')
    }

    def _cluster(self, citation: str) -> DistilledCluster:
        return DistilledCluster(
            cluster_key="k",
            rule="r",
            source_files=["/s.jsonl"],
            is_binding=False,
            verified_citation=citation,
            durable_destination="",
        )

    def test_smart_quote_citation_grounds_against_straight_quote_snippet(self) -> None:
        assert check_grounding(self._cluster("do not ship the “beta” build"), self._SNIPPET).reason is None

    def test_em_dash_citation_grounds_against_hyphen_snippet(self) -> None:
        snippet = {"/s.jsonl": normalize_ws('{"role": "user"} stop - do not build a new banner')}
        assert check_grounding(self._cluster("stop — do not build a new banner"), snippet).reason is None

    def test_invented_citation_still_rejected_after_fold(self) -> None:
        assert check_grounding(self._cluster("ship the “release” build now"), self._SNIPPET).reason is not None


class GroundingRejectionReasonTestCase(TestCase):
    """Each rejection cause logs its OWN reason, naming the offending value.

    Every falsy grounding return logged the citation message, so three of the four
    causes sent the reader looking at a citation that was never the problem.
    """

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.member = _write_member(self.tmp)

    def _reject(self, cluster: DistilledCluster) -> str:
        with self.assertLogs("teatree.loops.dream.engine", level="WARNING") as logs:
            outcome = write_clusters([cluster], _extract_of(self.member), dry_run=False)
        assert outcome == WriteOutcome(written=0, rejected=1)
        return "\n".join(logs.output)

    def test_empty_source_files_names_the_missing_sources(self) -> None:
        line = self._reject(
            DistilledCluster(
                cluster_key="bad",
                rule="r",
                source_files=[],
                is_binding=False,
                verified_citation=_CITATION,
                durable_destination="",
            )
        )
        assert "no source file" in line
        assert "verified_citation" not in line

    def test_uncited_path_names_the_path_and_the_extract(self) -> None:
        line = self._reject(
            DistilledCluster(
                cluster_key="bad",
                rule="r",
                source_files=["/nope/not-a-member.md"],
                is_binding=False,
                verified_citation=_CITATION,
                durable_destination="",
            )
        )
        assert "/nope/not-a-member.md" in line
        assert "not among the extract" in line

    def test_empty_citation_says_the_citation_is_empty(self) -> None:
        line = self._reject(
            DistilledCluster(
                cluster_key="bad",
                rule="r",
                source_files=[str(self.member.path)],
                is_binding=False,
                verified_citation="   ",
                durable_destination="",
            )
        )
        assert "verified_citation is empty" in line

    def test_absent_citation_quotes_what_it_could_not_find(self) -> None:
        line = self._reject(
            DistilledCluster(
                cluster_key="bad",
                rule="r",
                source_files=[str(self.member.path)],
                is_binding=False,
                verified_citation="a quote that never appears in the snippet text",
                durable_destination="",
            )
        )
        assert "a quote that never appears in the snippet text" in line
        assert "not present in a cited snippet" in line


class BareFilenameCitationTestCase(TestCase):
    """A cited bare filename is resolved against the extract's own snippet paths.

    The snippet index is keyed by absolute path; the distiller returns both forms in
    one batch, so the bare form was read as a path the extract never carried.
    """

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _cluster(self, source: str, *, citation: str = _CITATION) -> DistilledCluster:
        return DistilledCluster(
            cluster_key="bare",
            rule="Run the gate before pushing.",
            source_files=[source],
            is_binding=False,
            verified_citation=citation,
            durable_destination="",
        )

    def test_bare_filename_matching_a_snippet_is_recorded(self) -> None:
        member = _write_member(self.tmp, name="box-capacity-empirical-limits.md")
        outcome = write_clusters([self._cluster(member.path.name)], _extract_of(member), dry_run=False)
        assert outcome == WriteOutcome(written=1, rejected=0)
        row = ConsolidatedMemory.objects.get(cluster_key="bare")
        assert row.source_files == [str(member.path)]
        assert row.max_member_weight > 0

    def test_bare_filename_absent_from_the_extract_is_still_rejected(self) -> None:
        member = _write_member(self.tmp, name="box-capacity-empirical-limits.md")
        outcome = write_clusters([self._cluster("never-enumerated.md")], _extract_of(member), dry_run=False)
        assert outcome == WriteOutcome(written=0, rejected=1)

    def test_bare_filename_with_an_invented_quote_is_still_rejected(self) -> None:
        member = _write_member(self.tmp, name="box-capacity-empirical-limits.md")
        cluster = self._cluster(member.path.name, citation="a quote the snippet never carried")
        outcome = write_clusters([cluster], _extract_of(member), dry_run=False)
        assert outcome == WriteOutcome(written=0, rejected=1)

    def test_ambiguous_bare_filename_is_not_guessed(self) -> None:
        one, two = (self.tmp / "a", self.tmp / "b")
        one.mkdir()
        two.mkdir()
        members = [_write_member(one, name="notes.md"), _write_member(two, name="notes.md")]
        outcome = write_clusters([self._cluster("notes.md")], _extract_of(*members), dry_run=False)
        assert outcome == WriteOutcome(written=0, rejected=1)


class WeightedSnippetTestCase(TestCase):
    def test_is_frozen(self) -> None:
        snip = WeightedSnippet(path=Path("/x.md"), kind="memory", weight=5, text="t")
        with pytest.raises(AttributeError):
            snip.weight = 9  # ty: ignore[invalid-assignment] — the assignment IS the assertion: asserted to raise.


class DistilledClusterTestCase(TestCase):
    def test_is_frozen(self) -> None:
        cluster = DistilledCluster(
            cluster_key="k",
            rule="r",
            source_files=["/x.md"],
            is_binding=False,
            verified_citation="c",
            durable_destination="",
        )
        with pytest.raises(AttributeError):
            cluster.rule = "other"  # ty: ignore[invalid-assignment] — the assignment IS the assertion: asserted to raise.


#: Claude Code names a session's directory after the session's UUID; only such a directory is a session.
_SESSION = "11111111-2222-3333-4444-555555555555"


class TestEnumerateMembersMainTranscripts:
    def test_recent_main_jsonl_is_included(self, tmp_path: Path) -> None:
        slug_dir = tmp_path / "slug"
        slug_dir.mkdir()
        jsonl = slug_dir / "session-abc.jsonl"
        jsonl.write_text('{"type":"user"}\n')

        members = enumerate_members(
            projects_dir=tmp_path,
            task_output_roots=[],
            since=datetime.now(tz=UTC) - timedelta(hours=1),
        )

        assert any(m.path == jsonl and m.kind == "main" for m in members)

    def test_old_main_jsonl_is_excluded(self, tmp_path: Path) -> None:
        slug_dir = tmp_path / "slug"
        slug_dir.mkdir()
        jsonl = slug_dir / "old-session.jsonl"
        jsonl.write_text('{"type":"user"}\n')
        old_ts = time.time() - 3 * 24 * 3600
        os.utime(jsonl, (old_ts, old_ts))

        members = enumerate_members(
            projects_dir=tmp_path,
            task_output_roots=[],
            since=datetime.now(tz=UTC) - timedelta(hours=1),
        )

        assert not any(m.path == jsonl for m in members)

    def test_no_members_when_projects_dir_empty(self, tmp_path: Path) -> None:
        members = enumerate_members(
            projects_dir=tmp_path,
            task_output_roots=[],
            since=datetime.now(tz=UTC) - timedelta(hours=1),
        )
        assert members == []

    def test_file_reaped_after_enumeration_does_not_crash_the_read(self, tmp_path: Path) -> None:
        # A /tmp session .jsonl is actively reaped: it can vanish between the listing and
        # the read. The listing captured its stat once, and the read skips a vanished file.
        slug = tmp_path / "slug"
        slug.mkdir()
        (slug / "a.jsonl").write_text("BLOCK a\n")
        (slug / "b.jsonl").write_text("BLOCK b\n")

        members = enumerate_members(projects_dir=tmp_path, task_output_roots=[])
        (slug / "a.jsonl").unlink()
        extract = build_extract(members)

        assert {m.path.name for m in members} == {"a.jsonl", "b.jsonl"}
        assert [snippet.path.name for snippet in extract.snippets] == ["b.jsonl"]

    def test_nonexistent_projects_dir_returns_empty(self, tmp_path: Path) -> None:
        members = enumerate_members(
            projects_dir=tmp_path / "nonexistent",
            task_output_roots=[],
            since=datetime.now(tz=UTC) - timedelta(hours=1),
        )
        assert members == []


class TestEnumerateMembersSubagentTranscripts:
    def test_subagent_jsonl_picked_up_as_subagent_kind(self, tmp_path: Path) -> None:
        subagent_dir = tmp_path / "slug" / _SESSION / "subagents"
        subagent_dir.mkdir(parents=True)
        jsonl = subagent_dir / "agent-xyz.jsonl"
        jsonl.write_text('{"isSidechain":true}\n')

        members = enumerate_members(
            projects_dir=tmp_path,
            task_output_roots=[],
            since=datetime.now(tz=UTC) - timedelta(hours=1),
        )

        assert any(m.path == jsonl and m.kind == "subagent" for m in members)

    def test_multiple_subagent_files_all_included(self, tmp_path: Path) -> None:
        subagent_dir = tmp_path / "slug" / _SESSION / "subagents"
        subagent_dir.mkdir(parents=True)
        for i in range(3):
            (subagent_dir / f"agent-{i}.jsonl").write_text("{}\n")

        members = enumerate_members(
            projects_dir=tmp_path,
            task_output_roots=[],
            since=datetime.now(tz=UTC) - timedelta(hours=1),
        )

        subagent_members = [m for m in members if m.kind == "subagent"]
        assert len(subagent_members) == 3


class TestEnumerateMembersTaskOutput:
    def test_task_output_file_picked_up_as_task_output_kind(self, tmp_path: Path) -> None:
        tasks_dir = tmp_path / "slug" / "session-abc" / "tasks"
        tasks_dir.mkdir(parents=True)
        output_file = tasks_dir / "agent-id-123.output"
        output_file.write_text('{"isSidechain":true,"agentId":"agent-id-123"}\n')

        members = enumerate_members(
            projects_dir=tmp_path / "nonexistent",
            task_output_roots=[tmp_path],
            since=datetime.now(tz=UTC) - timedelta(hours=1),
        )

        assert any(m.path == output_file and m.kind == "task_output" for m in members)

    def test_old_task_output_excluded(self, tmp_path: Path) -> None:
        tasks_dir = tmp_path / "slug" / "session-abc" / "tasks"
        tasks_dir.mkdir(parents=True)
        output_file = tasks_dir / "old-agent.output"
        output_file.write_text("{}\n")
        old_ts = time.time() - 3 * 24 * 3600
        os.utime(output_file, (old_ts, old_ts))

        members = enumerate_members(
            projects_dir=tmp_path / "nonexistent",
            task_output_roots=[tmp_path],
            since=datetime.now(tz=UTC) - timedelta(hours=1),
        )

        assert not any(m.path == output_file for m in members)

    def test_all_four_source_types_collected(self, tmp_path: Path) -> None:
        projects = tmp_path / "projects"
        task_root = tmp_path / "tasks_tmp"

        (projects / "slug").mkdir(parents=True)
        (projects / "slug" / "main-session.jsonl").write_text("{}\n")

        memory_dir = projects / "slug" / "memory"
        memory_dir.mkdir(parents=True)
        (memory_dir / "feedback_x.md").write_text("BINDING: a lesson\n")

        subagent_dir = projects / "slug" / _SESSION / "subagents"
        subagent_dir.mkdir(parents=True)
        (subagent_dir / "agent-1.jsonl").write_text("{}\n")

        tasks_dir = task_root / "slug" / "sess" / "tasks"
        tasks_dir.mkdir(parents=True)
        (tasks_dir / "agent-2.output").write_text("{}\n")

        members = enumerate_members(
            projects_dir=projects,
            task_output_roots=[task_root],
            since=datetime.now(tz=UTC) - timedelta(hours=1),
        )

        kinds = {m.kind for m in members}
        assert kinds == {"memory", "main", "subagent", "task_output"}


class TestEnumerateMembersMemoryFiles:
    def test_memory_md_picked_up_as_memory_kind(self, tmp_path: Path) -> None:
        memory_dir = tmp_path / "slug" / "memory"
        memory_dir.mkdir(parents=True)
        md = memory_dir / "feedback_run_gate.md"
        md.write_text("BINDING: always run the gate\n")

        members = enumerate_members(
            projects_dir=tmp_path,
            task_output_roots=[],
            since=datetime.now(tz=UTC) - timedelta(hours=1),
        )

        assert any(m.path == md and m.kind == "memory" for m in members)

    def test_old_memory_md_is_still_included(self, tmp_path: Path) -> None:
        # Curated memory files are durable — re-read regardless of age, unlike
        # the recency-gated transcripts.
        memory_dir = tmp_path / "slug" / "memory"
        memory_dir.mkdir(parents=True)
        md = memory_dir / "feedback_old.md"
        md.write_text("BINDING: an old lesson\n")
        old_ts = time.time() - 90 * 24 * 3600
        os.utime(md, (old_ts, old_ts))

        members = enumerate_members(
            projects_dir=tmp_path,
            task_output_roots=[],
            since=datetime.now(tz=UTC) - timedelta(hours=1),
        )

        assert any(m.path == md and m.kind == "memory" for m in members)


class TestTranscriptMember:
    def test_is_frozen(self, tmp_path: Path) -> None:
        member = TranscriptMember(path=tmp_path / "x.jsonl", kind="main")
        with pytest.raises(AttributeError):
            member.kind = "other"  # ty: ignore[invalid-assignment] — the assignment IS the assertion: asserted to raise.


def _many_members(tmp_path: Path, count: int) -> list[TranscriptMember]:
    members: list[TranscriptMember] = []
    for i in range(count):
        f = tmp_path / f"feedback_{i:04d}.md"
        f.write_text(f"BINDING: lesson {i} — {_CITATION}")
        members.append(TranscriptMember(path=f, kind="memory"))
    return members


class ChunkedDistillTestCase(TestCase):
    """A large member set is distilled in batches and merged by cluster_key."""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_large_member_set_is_split_into_more_than_one_batch(self) -> None:
        members = _many_members(self.tmp, 9)
        extract = build_extract(members)
        seen_batch_sizes: list[int] = []

        def _spy(batch: ConsolidationExtract) -> list[DistilledCluster]:
            seen_batch_sizes.append(len(batch.snippets))
            return []

        with patch.dict(os.environ, {"T3_DREAM_MAX_DISTILL_MEMBERS": "4"}):
            distill.distill_in_batches(extract, distiller=_spy)

        assert len(seen_batch_sizes) > 1
        assert max(seen_batch_sizes) <= 4
        assert sum(seen_batch_sizes) == len(extract.snippets)

    def test_clusters_with_same_key_across_batches_are_merged_not_duplicated(self) -> None:
        members = _many_members(self.tmp, 8)
        extract = build_extract(members)

        def _spy(batch: ConsolidationExtract) -> list[DistilledCluster]:
            return [_cluster_for(TranscriptMember(path=batch.snippets[0].path, kind="memory"), key="shared")]

        with patch.dict(os.environ, {"T3_DREAM_MAX_DISTILL_MEMBERS": "3"}):
            outcome = distill.distill_in_batches(extract, distiller=_spy)

        keys = [c.cluster_key for c in outcome.clusters]
        assert keys.count("shared") == 1

    def test_run_consolidation_splits_oversized_extract(self) -> None:
        members = _many_members(self.tmp, 10)
        batch_count = {"n": 0}

        def _spy(batch: ConsolidationExtract) -> list[DistilledCluster]:
            batch_count["n"] += 1
            return []

        with (
            patch.object(engine, "enumerate_members", return_value=members),
            patch.dict(os.environ, {"T3_DREAM_MAX_DISTILL_MEMBERS": "3"}),
        ):
            run_consolidation(overlay="", since=None, dry_run=True, distill=DistillPolicy(_spy))

        assert batch_count["n"] > 1

    def test_one_failing_batch_is_isolated_and_counted_not_fatal(self) -> None:
        # F6.4: a batch whose distiller call RAISES must not discard the clusters
        # already distilled from the other batches (paid LLM work). The failure is
        # isolated per batch, counted, and the surviving clusters still land.
        members = _many_members(self.tmp, 9)
        extract = build_extract(members)
        calls = {"n": 0}

        def _spy(batch: ConsolidationExtract) -> list[DistilledCluster]:
            calls["n"] += 1
            if calls["n"] == 2:  # the middle batch blows up
                msg = "distiller boom"
                raise RuntimeError(msg)
            return [_cluster_for(TranscriptMember(path=batch.snippets[0].path, kind="memory"), key=f"k{calls['n']}")]

        with patch.dict(os.environ, {"T3_DREAM_MAX_DISTILL_MEMBERS": "3"}):
            outcome = distill.distill_in_batches(extract, distiller=_spy)

        assert calls["n"] == 3  # all three batches were attempted, the failure did not abort
        assert outcome.failed_batches == 1
        assert {c.cluster_key for c in outcome.clusters} == {"k1", "k3"}  # the survivors landed


class SilentEmptyBatchTestCase(TestCase):
    """A batch returning 0 clusters from non-empty input is surfaced, not swallowed."""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_empty_from_nonempty_batch_is_counted(self) -> None:
        members = _many_members(self.tmp, 4)
        with patch.object(engine, "enumerate_members", return_value=members):
            result = run_consolidation(overlay="", since=None, dry_run=True, distill=DistillPolicy(_no_clusters))
        assert result.empty_batches >= 1

    def test_empty_from_nonempty_batch_logs_warning(self) -> None:
        members = _many_members(self.tmp, 4)
        with (
            patch.object(engine, "enumerate_members", return_value=members),
            self.assertLogs("teatree.loops.dream.distill", level="WARNING") as captured,
        ):
            run_consolidation(overlay="", since=None, dry_run=True, distill=DistillPolicy(_no_clusters))
        assert any("0 cluster" in line for line in captured.output)

    def test_productive_batch_does_not_flag_empty(self) -> None:
        members = _many_members(self.tmp, 4)

        def _one(batch: ConsolidationExtract) -> list[DistilledCluster]:
            return [_cluster_for(TranscriptMember(path=batch.snippets[0].path, kind="memory"))]

        with patch.object(engine, "enumerate_members", return_value=members):
            result = run_consolidation(overlay="", since=None, dry_run=True, distill=DistillPolicy(_one))
        assert result.empty_batches == 0

    def test_empty_extract_does_not_flag_empty_batch(self) -> None:
        with patch.object(engine, "enumerate_members", return_value=[]):
            result = run_consolidation(overlay="", since=None, dry_run=True, distill=DistillPolicy(_no_clusters))
        assert result.empty_batches == 0

    def test_empty_batch_warning_surfaces_a_broken_reason(self) -> None:
        # A distiller signalling an unparsable reply makes the 0-cluster WARNING
        # name WHY, so an operator can tell a broken parse from a healthy no-consolidation.
        members = _many_members(self.tmp, 2)
        extract = build_extract(members)

        def _broken(_batch: ConsolidationExtract) -> DistillResult:
            return DistillResult(clusters=[], empty_reason=DistillEmptyReason.UNPARSABLE)

        with self.assertLogs("teatree.loops.dream.distill", level="WARNING") as captured:
            distill.distill_in_batches(extract, distiller=_broken)
        assert any("unparsable" in line for line in captured.output)

    def test_empty_batch_warning_surfaces_a_healthy_reason(self) -> None:
        members = _many_members(self.tmp, 2)
        extract = build_extract(members)

        def _healthy(_batch: ConsolidationExtract) -> DistillResult:
            return DistillResult(clusters=[], empty_reason=DistillEmptyReason.NOTHING_TO_CONSOLIDATE)

        with self.assertLogs("teatree.loops.dream.distill", level="WARNING") as captured:
            distill.distill_in_batches(extract, distiller=_healthy)
        assert any("nothing_to_consolidate" in line for line in captured.output)


class BrokenDistillationReachesTheResultTestCase(TestCase):
    """A distiller that could not do its job must be visible on the pass result.

    A broken reply (an unauthenticated `claude`, a truncated array) and a raising
    distiller both used to land as a WARNING on a pass that reported success, so a
    consolidation producing nothing was indistinguishable from a quiet night.
    """

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.members = _many_members(self.tmp, 2)

    def _run(self, distiller: object) -> DreamRunResult:
        with patch.object(engine, "enumerate_members", return_value=self.members):
            return run_consolidation(overlay="", since=None, dry_run=True, distill=DistillPolicy(distiller))

    def test_unparsable_reply_marks_the_distillation_broken(self) -> None:
        def _unparsable(_batch: ConsolidationExtract) -> DistillResult:
            return DistillResult(clusters=[], empty_reason=DistillEmptyReason.UNPARSABLE)

        result = self._run(_unparsable)
        assert result.broken_batches == 1
        assert result.distillation_broken is True

    def test_raising_distiller_marks_the_distillation_broken(self) -> None:
        def _boom(_batch: ConsolidationExtract) -> DistillResult:
            msg = "claude is not installed — the dream distiller cannot run"
            raise RuntimeError(msg)

        result = self._run(_boom)
        assert result.failed_batches == 1
        assert result.distillation_broken is True

    def test_healthy_empty_pass_is_not_broken(self) -> None:
        def _healthy(_batch: ConsolidationExtract) -> DistillResult:
            return DistillResult(clusters=[], empty_reason=DistillEmptyReason.NOTHING_TO_CONSOLIDATE)

        result = self._run(_healthy)
        assert result.broken_batches == 0
        assert result.distillation_broken is False

    def test_diagnostics_reach_the_result_so_the_cause_is_readable(self) -> None:
        def _not_logged_in(_batch: ConsolidationExtract) -> DistillResult:
            return DistillResult(
                clusters=[],
                empty_reason=DistillEmptyReason.UNPARSABLE,
                raw_excerpt="Not logged in · Please run /login",
            )

        result = self._run(_not_logged_in)
        assert any("Not logged in" in line for line in result.distill_diagnostics)


class ExtractKeepsEveryMemberTestCase(TestCase):
    """`build_extract` ranks the corpus; it never discards it for prompt budget."""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _dense_members(self, count: int) -> list[TranscriptMember]:
        members: list[TranscriptMember] = []
        for i in range(count):
            path = self.tmp / f"feedback_{i:04d}.md"
            path.write_text(f"BINDING: lesson {i} — {_CITATION} " + "x" * replay._PER_SNIPPET_CHARS)
            members.append(TranscriptMember(path=path, kind="memory"))
        return members

    def test_corpus_beyond_one_prompt_keeps_every_member(self) -> None:
        members = self._dense_members(3 * ConsolidationExtract.CHAR_CEILING // replay._PER_SNIPPET_CHARS)
        assert len(build_extract(members).snippets) == len(members)

    def test_no_member_is_clipped_for_a_corpus_wide_budget(self) -> None:
        members = self._dense_members(3 * ConsolidationExtract.CHAR_CEILING // replay._PER_SNIPPET_CHARS)
        assert {len(s.text) for s in build_extract(members).snippets} == {replay._PER_SNIPPET_CHARS}

    def test_ranking_still_puts_the_highest_signal_first(self) -> None:
        weights = [s.weight for s in build_extract(self._dense_members(40)).snippets]
        assert weights == sorted(weights, reverse=True)


class RunConsolidationEvalProposalTestCase(TestCase):
    """``run_consolidation`` wires the default-off eval-candidate phase."""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_off_by_default_proposes_nothing_and_writes_no_queue(self) -> None:
        out = self.tmp / "queue.jsonl"
        result = run_consolidation(overlay="", since=None, dry_run=False, distill=DistillPolicy(_no_clusters))
        assert result.evals_proposed == 0
        assert not out.exists()

    def test_request_writes_candidates_to_path(self) -> None:
        out = self.tmp / "queue.jsonl"
        sentinel = ProposedEval("x_under_load", "rule", _CITATION, ["f"], "")
        result = run_consolidation(
            overlay="",
            since=None,
            dry_run=False,
            distill=DistillPolicy(_no_clusters),
            eval_proposals=EvalProposalRequest(proposer=lambda _c, _e: [sentinel], out_path=out),
        )
        assert result.evals_proposed == 1
        assert out.exists()
        assert len(out.read_text(encoding="utf-8").splitlines()) == 1


class DistillCursorAtomicityTestCase(TransactionTestCase):
    """The cursor and the rows it CLAIMS exist commit together, or neither does.

    ``TransactionTestCase``, not ``TestCase``, and that is the whole point: a
    plain ``TestCase`` wraps the test in an outer atomic, which turns the inner
    ``transaction.atomic()`` into a savepoint whose rollback the test cannot
    observe — so the assertion passes with OR without the fix, and the defect
    ships. That is precisely the trap that let it through the first time.

    The seam under test is ``run_consolidation`` itself: the sibling test in
    ``test_distill.py`` hand-rolls the caller's half and never drives the engine
    with a write that raises, so reverting the ``atomic()`` wrapper leaves it
    green.
    """

    def _run_with_a_raising_write(self) -> None:
        outcome = distill.BatchDistillOutcome(
            clusters=[],
            empty_batches=0,
            next_cursor=_ADVANCED_CURSOR,
        )
        with (
            patch.object(distill, "distill_in_batches", return_value=outcome),
            patch.object(engine, "write_clusters", side_effect=RuntimeError("ledger write failed")),
            pytest.raises(RuntimeError, match="ledger write failed"),
        ):
            run_consolidation(overlay="", since=None, dry_run=False, distill=DistillPolicy(_no_clusters))

    def test_a_raising_write_leaves_the_distill_cursor_unadvanced(self) -> None:
        DreamRunMarker.objects.update_or_create(name=DreamRunMarker.NAME, defaults={"distill_cursor": _SEEDED_CURSOR})

        self._run_with_a_raising_write()

        marker = DreamRunMarker.objects.get(name=DreamRunMarker.NAME)
        assert marker.distill_cursor == _SEEDED_CURSOR, (
            "the cursor advanced over a window whose clusters were never written — the rotation "
            "does not revisit a skipped window until it has wrapped the whole corpus, so that is "
            "permanent memory loss"
        )

    def test_a_raising_write_lands_no_consolidated_memory_row(self) -> None:
        DreamRunMarker.objects.update_or_create(name=DreamRunMarker.NAME, defaults={"distill_cursor": _SEEDED_CURSOR})

        self._run_with_a_raising_write()

        assert ConsolidatedMemory.objects.count() == 0


_PERSON_SAYS = "the order report must list every article number and never only the colours we counted yesterday"
_PERSON_LINE = f'{{"role": "user"}} {_PERSON_SAYS}. Put it in skills/rules/RULES.md please.'
_FACTORY_LINE = '{"role": "assistant"} Card 42: Shall I raise the retry limit? Options: Yes, No.'


def _card_extract(*lines: str) -> ConsolidationExtract:
    snippet = WeightedSnippet(path=Path("slack-card/42"), kind="slack_card", weight=90, text="\n".join(lines))
    return ConsolidationExtract(snippets=(snippet,))


def _card_cluster(*, rule: str, citation: str, destination: str = "") -> DistilledCluster:
    return DistilledCluster(
        cluster_key="card-cluster",
        rule=rule,
        source_files=["slack-card/42"],
        is_binding=False,
        verified_citation=citation,
        durable_destination=destination,
    )


class FindingsPointAtTheirSourceTestCase(TestCase):
    """A finding is the factory's own words and cites its source by id; a message can neither teach it nor steer it."""

    def test_a_rule_that_copies_a_persons_run_is_stored_restated_with_a_pointer_to_the_card(self) -> None:
        cluster = _card_cluster(rule=f"Remember that {_PERSON_SAYS}.", citation=_PERSON_SAYS)

        outcome = write_clusters([cluster], _card_extract(_FACTORY_LINE, _PERSON_LINE), dry_run=False)

        row = ConsolidatedMemory.objects.get(cluster_key="card-cluster")
        assert outcome == WriteOutcome(written=1, rejected=0)
        assert row.rule == "Remember that (see card 42)."
        assert row.verified_citation == "card 42"
        assert scan_body(
            f"{row.rule} {row.verified_citation}", operator_messages=[_PERSON_SAYS], prose_run_words=8
        ) == (Verdict(CLEAN))

    def test_a_quote_that_lands_only_on_the_factorys_own_card_lines_teaches_nothing(self) -> None:
        cluster = _card_cluster(rule="Never ask this.", citation="Shall I raise the retry limit?")

        outcome = write_clusters([cluster], _card_extract(_FACTORY_LINE, _PERSON_LINE), dry_run=False)

        assert outcome == WriteOutcome(written=0, rejected=1)
        assert not ConsolidatedMemory.objects.exists()

    def test_the_same_quote_in_a_session_is_still_a_lesson(self) -> None:
        session = WeightedSnippet(
            path=Path("/p/7f3a.jsonl"),
            kind="main",
            weight=90,
            text='{"role": "assistant"} Card 42: Shall I raise the retry limit? Options: Yes, No.',
        )
        cluster = replace(
            _card_cluster(rule="Never ask this.", citation="Shall I raise the retry limit?"),
            source_files=["/p/7f3a.jsonl"],
        )

        outcome = write_clusters([cluster], ConsolidationExtract(snippets=(session,)), dry_run=False)

        assert outcome == WriteOutcome(written=1, rejected=0)
        assert ConsolidatedMemory.objects.get(cluster_key="card-cluster").verified_citation == "session 7f3a"

    def test_a_destination_a_person_wrote_is_not_taken_and_one_they_did_not_write_is(self) -> None:
        said = _card_cluster(rule="List article numbers.", citation=_PERSON_SAYS, destination="skills/rules/RULES.md")
        own = replace(said, cluster_key="own", durable_destination="src/teatree/loops/dream/engine.py")
        extract = _card_extract(_FACTORY_LINE, _PERSON_LINE)

        write_clusters([said, own], extract, dry_run=False)

        assert ConsolidatedMemory.objects.get(cluster_key="card-cluster").durable_destination == ""
        assert (
            ConsolidatedMemory.objects.get(cluster_key="own").durable_destination == "src/teatree/loops/dream/engine.py"
        )

    def test_a_path_a_person_wrote_is_not_left_in_the_rule_and_one_they_did_not_write_is(self) -> None:
        cluster = _card_cluster(
            rule="Fix it in skills/rules/RULES.md and in src/teatree/loops/dream/engine.py.", citation=_PERSON_SAYS
        )

        write_clusters([cluster], _card_extract(_FACTORY_LINE, _PERSON_LINE), dry_run=False)

        assert (
            ConsolidatedMemory.objects.get(cluster_key="card-cluster").rule
            == "Fix it in (see card 42) and in src/teatree/loops/dream/engine.py."
        )

    def test_a_destination_only_a_message_the_finding_does_not_cite_holds_is_kept(self) -> None:
        elsewhere = WeightedSnippet(
            path=Path("slack-dm/2026-08-19.jsonl"),
            kind="slack_dm",
            weight=90,
            text='{"role": "user"} Put it in src/teatree/loops/dream/engine.py please.',
        )
        cluster = _card_cluster(
            rule="List article numbers.", citation=_PERSON_SAYS, destination="src/teatree/loops/dream/engine.py"
        )
        extract = ConsolidationExtract(snippets=(*_card_extract(_FACTORY_LINE, _PERSON_LINE).snippets, elsewhere))

        write_clusters([cluster], extract, dry_run=False)

        assert (
            ConsolidatedMemory.objects.get(cluster_key="card-cluster").durable_destination
            == "src/teatree/loops/dream/engine.py"
        )
