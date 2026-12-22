"""Dreaming Pass 2 — promote core-generic memories into teatree fixes.

Pass 1 writes consolidated rules into the ``ConsolidatedMemory`` ledger; on its
own that is "retro with a database". Pass 2 drains the ledger: it triages each
row as user-specific (legitimately stays as memory) or core-generic (a confession
that teatree core has a workflow gap), files a teatree backlog ticket for the
core-generic ones, and retires the prose once the linked fix lands.

These tests drive the classify → ticket → retire lifecycle with an INJECTED
classifier and a fake code host, so Pass 2 is fully testable without an LLM and
without a live forge.
"""

import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.models import ConsolidatedMemory
from teatree.core.models.dream_gap_ledger import record_gap_disposition
from teatree.core.models.ticket import Ticket
from teatree.loops.dream import batch_promote as bp_module
from teatree.loops.dream.batch_promote import PromotionBatch
from teatree.loops.dream.destination import DestinationVerdict
from teatree.loops.dream.gap_attach import attach_dream_gaps
from teatree.loops.dream.merge import BindingConflict
from teatree.loops.dream.promote_memory import (
    MemoryDisposition,
    delete_source_memory_files,
    file_core_gap_tickets,
    retire_resolved_memories,
    triage_disposition,
)
from teatree.loops.dream.retro_finding import promote_finding, record_finding
from tests.teatree_loops.dream._own_umbrella import claims_self, ours


def _row(
    *,
    destination: str = "skills/ship/SKILL.md",
    binding: bool = False,
    source_files: list | None = None,
) -> ConsolidatedMemory:
    # No caller ever overrides these — kept fixed so the fixture stays under the
    # 5-kwarg complexity cap without a suppression (ac-django-no-complexity-suppressions).
    return ConsolidatedMemory.objects.create(
        cluster_key="k1",
        rule="Run the tree-wide health gate before any push.",
        source_files=source_files if source_files is not None else ["feedback_run_gate.md"],
        durable_destination=destination,
        is_binding=binding,
        member_count=1,
        max_member_weight=90,
        status=ConsolidatedMemory.Status.VERIFIED,
        verified_citation="pushed without running the gate, CI went red",
    )


UMBRELLA = "https://github.com/souliane/teatree/issues/2663"


def _fake_host(*, body: str = "## Open gaps\n") -> CodeHostBackend:
    host = claims_self(MagicMock(spec=CodeHostBackend))
    host.search_open_issues.return_value = []
    host.get_issue.return_value = ours({"body": body})
    host.update_issue.return_value = {"number": 2663}
    return host


def _stateful_forge() -> CodeHostBackend:
    state = {"body": "## Host issue\n"}

    def _update(**kwargs: object) -> dict[str, int]:
        state["body"] = str(kwargs["body"])
        return {"number": 56}

    forge = claims_self(MagicMock(spec=CodeHostBackend))
    forge.get_issue.side_effect = lambda *_a, **_k: ours({"body": state["body"]})
    forge.update_issue.side_effect = _update
    forge.repo_for_issue_url.return_value = "souliane/teatree"
    return forge


class TriageDispositionTestCase(TestCase):
    """The default classifier reads the durable_destination hint to split the two kinds."""

    def test_skill_destination_is_a_core_gap(self) -> None:
        # A rule whose durable home is a teatree skill/code path is generic teatree
        # doctrine — a workflow gap to fix in code, not a personal memory.
        row = _row(destination="skills/ship/SKILL.md")
        assert triage_disposition(row) is MemoryDisposition.CORE_GAP

    def test_src_destination_is_a_core_gap(self) -> None:
        row = _row(destination="src/teatree/core/gates.py")
        assert triage_disposition(row) is MemoryDisposition.CORE_GAP

    def test_personal_memory_destination_is_user_specific(self) -> None:
        # A rule whose home is a personal memory topic file is user-specific.
        row = _row(destination="feedback/editor_preference.md")
        assert triage_disposition(row) is MemoryDisposition.USER_SPECIFIC

    def test_empty_destination_is_user_specific_conservative(self) -> None:
        # No durable-home hint → keep as memory (conservative: never file a ticket
        # for a row we cannot confidently classify as a teatree-core gap).
        row = _row(destination="")
        assert triage_disposition(row) is MemoryDisposition.USER_SPECIFIC

    def test_memory_shaped_destination_is_now_a_core_gap(self) -> None:
        # Before this, EVERY memory/<slug>.md destination was ungrounded and
        # kept as memory forever, so batching had nothing to batch. A memory-shaped
        # destination now promotes.
        row = _row(destination="memory/push-success-must-be-verified-by-ls-remote.md")
        assert triage_disposition(row) is MemoryDisposition.CORE_GAP

    def test_cited_core_path_recovers_an_ungrounded_hint(self) -> None:
        row = _row(destination="unknown location")
        row.verified_citation = "Observed in src/teatree/loops/dream/promote_memory.py:71"
        row.save(update_fields=["verified_citation"])

        assert triage_disposition(row) is MemoryDisposition.CORE_GAP


class FileCoreGapTicketsTestCase(TestCase):
    """Core-gap rows queue into the pass's batch — never a triage issue, never alone."""

    def test_core_gap_row_is_queued_for_the_sweep_and_mints_nothing(self) -> None:
        from teatree.core.models.task import Task

        umbrella = Ticket.objects.create(issue_url=UMBRELLA)
        row = _row(destination="skills/ship/SKILL.md")
        batch = PromotionBatch()
        outcomes = file_core_gap_tickets(umbrella_url=UMBRELLA, batch=batch)
        assert len(outcomes) == 1
        assert outcomes[0].filed is True
        row.refresh_from_db()
        assert row.disposition == ConsolidatedMemory.Disposition.CORE_GAP_NEEDS_TICKET

        bp_module.promote_batch(umbrella_url=UMBRELLA, batch=batch)

        umbrella.refresh_from_db()
        assert [entry["gap_key"] for entry in umbrella.extra["dream_gap_pending"]] == ["k1"]
        assert not Ticket.objects.filter(extra__dream_gap_batch__isnull=False).exists()
        assert not Task.objects.exists()

    def test_findings_already_waiting_reach_the_pending_ledger_on_the_first_pass_with_no_umbrella_row(self) -> None:
        for key in ("k1", "k2", "k3"):
            ConsolidatedMemory.objects.create(
                cluster_key=key,
                rule=f"Run the gate before pushing ({key}).",
                source_files=[f"/sessions/{key}.jsonl"],
                member_count=1,
                max_member_weight=90,
                verified_citation=f"session {key}",
                durable_destination="skills/ship/SKILL.md",
            )
        batch = PromotionBatch()
        file_core_gap_tickets(umbrella_url=UMBRELLA, batch=batch)

        bp_module.promote_batch(umbrella_url=UMBRELLA, batch=batch)

        umbrella = Ticket.objects.get(issue_url=UMBRELLA)
        assert {entry["gap_key"] for entry in umbrella.extra["dream_gap_pending"]} == {"k1", "k2", "k3"}
        assert not ConsolidatedMemory.objects.needs_ticket().exists()

    def test_user_specific_row_is_classified_and_files_nothing(self) -> None:
        row = _row(destination="feedback/tone.md")
        batch = PromotionBatch()
        file_core_gap_tickets(umbrella_url=UMBRELLA, batch=batch)
        row.refresh_from_db()
        assert row.disposition == ConsolidatedMemory.Disposition.USER_SPECIFIC_KEEP
        assert batch.pending == []

    def test_an_already_queued_gap_is_not_queued_again(self) -> None:
        umbrella = Ticket.objects.create(issue_url=UMBRELLA)
        _row(destination="skills/ship/SKILL.md")
        first = PromotionBatch()
        file_core_gap_tickets(umbrella_url=UMBRELLA, batch=first)
        bp_module.promote_batch(umbrella_url=UMBRELLA, batch=first)

        second = PromotionBatch()
        file_core_gap_tickets(umbrella_url=UMBRELLA, batch=second)

        umbrella.refresh_from_db()
        assert second.pending == []
        assert len(umbrella.extra["dream_gap_pending"]) == 1

    def test_bare_reference_title_is_withheld_not_promoted(self) -> None:
        from unittest.mock import patch

        _row(destination="skills/ship/SKILL.md")
        batch = PromotionBatch()
        with patch("teatree.loops.dream.umbrella_ledger.find_bare_references", return_value=["customer-name"]):
            outcomes = file_core_gap_tickets(umbrella_url=UMBRELLA, batch=batch)
        assert outcomes[0].filed is False
        assert outcomes[0].withheld is True
        assert batch.pending == []
        assert not Ticket.objects.exists()

    def test_dry_run_writes_nothing_and_never_strands_the_gap(self) -> None:
        # F6.1: a preview must NOT advance the disposition. Advancing it before the
        # dry-run guard moved the row out of untriaged() while its promotion was
        # skipped, so the gap sat in CORE_GAP_NEEDS_TICKET with no drain — detected but
        # never fixed. A dry run now leaves the row UNTRIAGED so the next real pass
        # drains it faithfully, and queues no gap.
        row = _row(destination="skills/ship/SKILL.md")
        batch = PromotionBatch()
        outcomes = file_core_gap_tickets(umbrella_url=UMBRELLA, batch=batch, dry_run=True)
        row.refresh_from_db()
        assert outcomes == []
        assert row.disposition == ConsolidatedMemory.Disposition.UNTRIAGED
        assert batch.pending == []

    def test_stranded_core_gap_row_is_drained_and_promoted(self) -> None:
        # F6.1(b): a row a PRIOR pass classified CORE_GAP_NEEDS_TICKET but never
        # promoted (no ticket recorded) is drained by needs_ticket() and driven onto
        # the umbrella — so a detected gap can never sit un-promoted forever.
        from teatree.core.models.task import Task

        row = _row(destination="skills/ship/SKILL.md")
        row.classify_core_gap()  # prior pass left it here with no ticket + no promotion
        assert not ConsolidatedMemory.objects.untriaged().exists()  # not in the untriaged queue
        umbrella = Ticket.objects.create(issue_url=UMBRELLA)
        batch = PromotionBatch()
        outcomes = file_core_gap_tickets(umbrella_url=UMBRELLA, batch=batch)
        assert len(outcomes) == 1
        assert outcomes[0].filed is True
        bp_module.promote_batch(umbrella_url=UMBRELLA, batch=batch)
        umbrella.refresh_from_db()
        assert [entry["gap_key"] for entry in umbrella.extra["dream_gap_pending"]] == ["k1"]
        assert not Task.objects.exists()

    def test_a_new_core_gap_is_not_double_promoted_in_one_pass(self) -> None:
        # The needs_ticket() drain reads the queue BEFORE the untriaged loop classifies
        # a new core gap, so a row classified this pass is promoted exactly once, never
        # re-drained into a second outcome.
        _row(destination="skills/ship/SKILL.md")
        batch = PromotionBatch()
        outcomes = file_core_gap_tickets(umbrella_url=UMBRELLA, batch=batch)
        assert len(outcomes) == 1

    def test_unreadable_core_tree_does_not_demote_a_classified_gap(self) -> None:
        row = _row(destination="unknown/path.py")
        row.classify_core_gap()
        verdict = DestinationVerdict(
            rel_path="unknown/path.py", in_core_tree=False, verifiable=False, reason="core tree unavailable"
        )

        with patch("teatree.loops.dream.promote_memory.evidence_destination", return_value=verdict):
            outcomes = file_core_gap_tickets(umbrella_url=UMBRELLA, batch=PromotionBatch())

        row.refresh_from_db()
        assert outcomes[0].withheld is True
        assert row.disposition == ConsolidatedMemory.Disposition.CORE_GAP_NEEDS_TICKET

    def test_a_queued_gap_is_stamped_with_its_promotion_anchor_and_leaves_the_queue(self) -> None:
        row = _row()
        Ticket.objects.create(issue_url=UMBRELLA)
        batch = PromotionBatch()
        file_core_gap_tickets(umbrella_url=UMBRELLA, batch=batch)
        bp_module.promote_batch(umbrella_url=UMBRELLA, batch=batch)

        row.refresh_from_db()
        assert row.disposition == ConsolidatedMemory.Disposition.TICKETED
        assert row.ticket_url.startswith(f"{UMBRELLA}#dream-batch=")
        assert not ConsolidatedMemory.objects.needs_ticket().exists()

        next_batch = PromotionBatch()
        assert file_core_gap_tickets(umbrella_url=UMBRELLA, batch=next_batch) == []
        assert next_batch.already_covered == 0

    def _batch_ticket_covering_k1(self, **extra: object) -> Ticket:
        return Ticket.objects.create(
            issue_url=f"{UMBRELLA}#dream-batch=covering",
            role=Ticket.Role.AUTHOR,
            short_description="Dream batch",
            extra={"dream_gap_batch": [{"gap_key": "k1", "cluster_key": "k1"}], **extra},
        )

    def test_a_row_is_never_attached_to_a_reconciled_ticket(self) -> None:
        row = _row()
        row.classify_core_gap()
        self._batch_ticket_covering_k1(
            dream_gap_reconciled_at="2026-01-01T00:00:00", dream_gap_claimed_delivered=["k1"]
        )

        file_core_gap_tickets(umbrella_url=UMBRELLA, batch=PromotionBatch())

        self._assert_still_queued(row)

    def test_a_withheld_row_is_never_back_filled_onto_its_covering_ticket(self) -> None:
        row = _row()
        row.classify_core_gap()
        self._batch_ticket_covering_k1()

        with patch("teatree.loops.dream.umbrella_ledger.find_bare_references", return_value=["customer-name"]):
            file_core_gap_tickets(umbrella_url=UMBRELLA, batch=PromotionBatch())

        self._assert_still_queued(row)

    def _assert_still_queued(self, row: ConsolidatedMemory) -> None:
        row.refresh_from_db()
        assert row.disposition == ConsolidatedMemory.Disposition.CORE_GAP_NEEDS_TICKET
        assert row.ticket_url == ""

    def test_a_withheld_gap_is_never_stamped(self) -> None:
        row = _row()
        row.classify_core_gap()
        batch = PromotionBatch()
        with patch("teatree.loops.dream.umbrella_ledger.find_bare_references", return_value=["customer-name"]):
            file_core_gap_tickets(umbrella_url=UMBRELLA, batch=batch)
        bp_module.promote_batch(umbrella_url=UMBRELLA, batch=batch)
        self._assert_still_queued(row)

    def test_an_ungrounded_gap_is_never_stamped(self) -> None:
        row = _row(destination="src/teatree/ghost_pkg/ghost.py")
        row.classify_core_gap()
        batch = PromotionBatch()
        file_core_gap_tickets(umbrella_url=UMBRELLA, batch=batch)
        bp_module.promote_batch(umbrella_url=UMBRELLA, batch=batch)
        row.refresh_from_db()
        assert (row.disposition, row.ticket_url) == (ConsolidatedMemory.Disposition.USER_SPECIFIC_KEEP, "")

    def test_a_dry_run_gap_is_never_stamped(self) -> None:
        row = _row()
        row.classify_core_gap()
        batch = PromotionBatch()
        file_core_gap_tickets(umbrella_url=UMBRELLA, batch=batch, dry_run=True)
        bp_module.promote_batch(umbrella_url=UMBRELLA, batch=batch, dry_run=True)
        self._assert_still_queued(row)

    def test_a_failed_queue_write_rolls_the_stamp_back(self) -> None:
        row = _row()
        Ticket.objects.create(issue_url=UMBRELLA)
        batch = PromotionBatch()
        file_core_gap_tickets(umbrella_url=UMBRELLA, batch=batch)
        with (
            patch.object(Ticket, "merge_extra", side_effect=RuntimeError("db down")),
            pytest.raises(RuntimeError),
        ):
            bp_module.promote_batch(umbrella_url=UMBRELLA, batch=batch)
        assert ConsolidatedMemory.objects.needs_ticket().filter(pk=row.pk).exists()


def _conflict(survivor: str = "feedback_bind_one", absorbed: str = "feedback_bind_two") -> BindingConflict:
    return BindingConflict(
        survivor_name=survivor,
        absorbed_name=absorbed,
        survivor_path=Path(f"/m/{survivor}.md"),
        absorbed_path=Path(f"/m/{absorbed}.md"),
    )


class RetireResolvedMemoriesTestCase(TestCase):
    """A TICKETED row whose linked ticket is closed is retired (prose archived)."""

    def test_closed_ticket_retires_the_memory(self) -> None:
        row = _row(destination="skills/ship/SKILL.md")
        row.classify_core_gap()
        row.mark_ticketed("https://github.com/souliane/teatree/issues/42")
        host = claims_self(MagicMock(spec=CodeHostBackend))
        host.get_issue.return_value = ours({"state": "closed"})
        retired = retire_resolved_memories(host)
        assert len(retired) == 1
        row.refresh_from_db()
        assert row.disposition == ConsolidatedMemory.Disposition.RESOLVED_RETIRED

    def test_open_ticket_keeps_the_memory(self) -> None:
        row = _row(destination="skills/ship/SKILL.md")
        row.classify_core_gap()
        row.mark_ticketed("https://github.com/souliane/teatree/issues/42")
        host = claims_self(MagicMock(spec=CodeHostBackend))
        host.get_issue.return_value = ours({"state": "open"})
        retired = retire_resolved_memories(host)
        assert retired == []
        row.refresh_from_db()
        assert row.disposition == ConsolidatedMemory.Disposition.TICKETED

    def test_binding_row_is_never_retired(self) -> None:
        row = _row(destination="skills/ship/SKILL.md", binding=True)
        row.classify_core_gap()
        row.mark_ticketed("https://github.com/souliane/teatree/issues/42")
        host = claims_self(MagicMock(spec=CodeHostBackend))
        host.get_issue.return_value = ours({"state": "closed"})
        retired = retire_resolved_memories(host)
        # BINDING feedback is load-bearing user doctrine — never silently dropped.
        assert retired == []
        row.refresh_from_db()
        assert row.disposition == ConsolidatedMemory.Disposition.TICKETED

    def test_unresolvable_issue_state_keeps_the_memory(self) -> None:
        row = _row(destination="skills/ship/SKILL.md")
        row.classify_core_gap()
        row.mark_ticketed("https://github.com/souliane/teatree/issues/42")
        host = claims_self(MagicMock(spec=CodeHostBackend))
        host.get_issue.side_effect = RuntimeError("forge down")
        retired = retire_resolved_memories(host)
        # A forge error must not retire a memory whose fix may not have landed.
        assert retired == []
        row.refresh_from_db()
        assert row.disposition == ConsolidatedMemory.Disposition.TICKETED

    def test_injected_is_resolved_predicate_drives_retirement(self) -> None:
        # The umbrella reconcile path retires off the gap-fix Ticket's authoritative
        # MERGED state, not a fragile forge re-read — via an injected predicate.
        row = _row(destination="skills/ship/SKILL.md")
        row.classify_core_gap()
        row.mark_ticketed("https://github.com/souliane/teatree/pull/9100")
        host = claims_self(MagicMock(spec=CodeHostBackend))
        host.get_issue.side_effect = AssertionError("the injected predicate must not round-trip the forge")
        retired = retire_resolved_memories(host, is_resolved=lambda _row: True)
        assert len(retired) == 1
        row.refresh_from_db()
        assert row.disposition == ConsolidatedMemory.Disposition.RESOLVED_RETIRED


class RetroFindingSharesTheRetirementPathTestCase(TestCase):
    """A retro-recorded finding retires through the SAME drain, not a forked one.

    Retro no longer persists a lesson as a memory file: it records the finding in
    this ledger and promotes it onto the umbrella. The proof that this is reuse
    rather than a parallel mechanism is the end of the line — the row retires
    through ``retire_resolved_memories`` when its fix Ticket reaches MERGED,
    driven by the umbrella reconciler, with no retro-specific code in the path.
    """

    def test_a_retro_finding_retires_when_the_host_it_was_folded_into_merges(self) -> None:
        rule = "Run the tree-wide health gate before any push."
        umbrella = Ticket.objects.create(issue_url=UMBRELLA)
        row = record_finding(
            rule=rule, citation="pushed without running the gate, CI went red", destination="skills/ship/SKILL.md"
        )
        promote_finding(rule=rule, umbrella_url=UMBRELLA)
        host = Ticket.objects.create(issue_url="https://github.com/souliane/teatree/issues/56")
        forge = _stateful_forge()
        attached = attach_dream_gaps(host, [{"gap_key": row.cluster_key}], umbrella=umbrella, code_host=forge)
        assert attached.attached == [row.cluster_key]

        record_gap_disposition(host, row.cluster_key, citation="the push gate now runs the lane")
        host.pull_requests.create(
            url="https://github.com/souliane/teatree/pull/9100", repo="souliane/teatree", iid="9100", state="merged"
        )
        host.state = Ticket.State.MERGED
        host.save()

        assert len(bp_module.reconcile_batches(forge, umbrella_url=UMBRELLA)) == 1
        row.refresh_from_db()
        assert row.disposition == ConsolidatedMemory.Disposition.RESOLVED_RETIRED


class DeleteSourceMemoryFilesTestCase(TestCase):
    """Retirement DELETES a promoted gap's source memory file(s) — 'memory tends to zero'."""

    def test_a_memory_dir_source_file_is_deleted_and_confirmed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            memory_dir = Path(tmp) / "project" / "memory"
            memory_dir.mkdir(parents=True)
            source = memory_dir / "feedback_run_gate.md"
            source.write_text("the lesson")
            row = _row(source_files=[str(source)])
            with patch("teatree.memory_audit.discover_memory_dirs", return_value=[memory_dir]):
                assert delete_source_memory_files(row) is True
            assert not source.exists()

    def test_a_non_memory_source_is_never_touched(self) -> None:
        # A row's source_files may carry a non-memory reference (e.g. a transcript
        # path) — only a memory-dir .md candidate is ever a delete target.
        with tempfile.TemporaryDirectory() as tmp:
            memory_dir = Path(tmp) / "project" / "memory"
            memory_dir.mkdir(parents=True)
            outside = Path(tmp) / "sessions" / "session-a.jsonl"
            outside.parent.mkdir(parents=True)
            outside.write_text("transcript")
            row = _row(source_files=[str(outside)])
            with patch("teatree.memory_audit.discover_memory_dirs", return_value=[memory_dir]):
                assert delete_source_memory_files(row) is True
            assert outside.exists()

    def test_no_discovered_memory_dirs_is_vacuously_confirmed(self) -> None:
        row = _row(source_files=["feedback_run_gate.md"])
        with patch("teatree.memory_audit.discover_memory_dirs", return_value=[]):
            assert delete_source_memory_files(row) is True

    def test_an_unconfirmable_delete_is_reported_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            memory_dir = Path(tmp) / "project" / "memory"
            memory_dir.mkdir(parents=True)
            source = memory_dir / "feedback_run_gate.md"
            source.write_text("the lesson")
            row = _row(source_files=[str(source)])
            with (
                patch("teatree.memory_audit.discover_memory_dirs", return_value=[memory_dir]),
                patch("pathlib.Path.unlink", side_effect=OSError("permission denied")),
            ):
                assert delete_source_memory_files(row) is False
            assert source.exists()

    def test_retire_deletes_the_file_before_retiring_the_row(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            memory_dir = Path(tmp) / "project" / "memory"
            memory_dir.mkdir(parents=True)
            source = memory_dir / "feedback_run_gate.md"
            source.write_text("the lesson")
            row = _row(source_files=[str(source)])
            row.classify_core_gap()
            row.mark_ticketed("https://github.com/souliane/teatree/issues/42")
            host = MagicMock(spec=CodeHostBackend)
            host.get_issue.return_value = {"state": "closed"}

            with patch("teatree.memory_audit.discover_memory_dirs", return_value=[memory_dir]):
                retired = retire_resolved_memories(host)

            assert len(retired) == 1
            assert not source.exists()
            row.refresh_from_db()
            assert row.disposition == ConsolidatedMemory.Disposition.RESOLVED_RETIRED

    def test_routed_fix_does_not_delete_absorbed_rows_extra_lesson(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            memory_dir = Path(tmp) / "project" / "memory"
            memory_dir.mkdir(parents=True)
            routed_file = memory_dir / "routed.md"
            extra_file = memory_dir / "extra.md"
            routed_file.write_text("routed lesson")
            extra_file.write_text("extra lesson")
            routed = _row(source_files=[str(routed_file)])
            routed.classify_core_gap()
            routed.mark_ticketed("https://github.com/souliane/teatree/issues/42")
            new = ConsolidatedMemory.record_cluster(
                cluster_key="k2",
                rule="Keep the extra lesson.",
                source_files=[str(routed_file), str(extra_file)],
                member_count=2,
                max_member_weight=90,
                is_binding=False,
                verified_citation="a cited mistake",
            )
            assert ConsolidatedMemory.objects.supersede_covered_by(new) == [new]

            with patch("teatree.memory_audit.discover_memory_dirs", return_value=[memory_dir]):
                retire_resolved_memories(MagicMock(spec=CodeHostBackend), is_resolved=lambda _row: True)

            assert not routed_file.exists()
            assert extra_file.exists()
            new.refresh_from_db()
            assert new.status == ConsolidatedMemory.Status.SUPERSEDED

    def test_retire_defers_the_row_when_the_file_cannot_be_confirmed_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            memory_dir = Path(tmp) / "project" / "memory"
            memory_dir.mkdir(parents=True)
            source = memory_dir / "feedback_run_gate.md"
            source.write_text("the lesson")
            row = _row(source_files=[str(source)])
            row.classify_core_gap()
            row.mark_ticketed("https://github.com/souliane/teatree/issues/42")
            host = MagicMock(spec=CodeHostBackend)
            host.get_issue.return_value = {"state": "closed"}

            with (
                patch("teatree.memory_audit.discover_memory_dirs", return_value=[memory_dir]),
                patch("pathlib.Path.unlink", side_effect=OSError("permission denied")),
            ):
                retired = retire_resolved_memories(host)

            assert retired == []
            row.refresh_from_db()
            assert row.disposition == ConsolidatedMemory.Disposition.TICKETED

    def test_binding_row_source_file_is_never_deleted(self) -> None:
        # BINDING is filtered out before delete_source_memory_files is ever reached —
        # the exemption is permanent, hand-flagged doctrine.
        with tempfile.TemporaryDirectory() as tmp:
            memory_dir = Path(tmp) / "project" / "memory"
            memory_dir.mkdir(parents=True)
            source = memory_dir / "feedback_binding.md"
            source.write_text("binding doctrine")
            row = _row(source_files=[str(source)], binding=True)
            row.classify_core_gap()
            row.mark_ticketed("https://github.com/souliane/teatree/issues/42")
            host = MagicMock(spec=CodeHostBackend)
            host.get_issue.return_value = {"state": "closed"}

            with patch("teatree.memory_audit.discover_memory_dirs", return_value=[memory_dir]):
                retired = retire_resolved_memories(host)

            assert retired == []
            assert source.exists()
            row.refresh_from_db()
            assert row.disposition == ConsolidatedMemory.Disposition.TICKETED


class UngroundedDestinationTestCase(TestCase):
    """A destination naming no place in the core tree is never promoted to a fix.

    The pre-fix classifier matched a prefix, so an invented package scheduled a coding
    task for a fix that had nowhere to land.
    """

    GHOST = "src/teatree/ghost_pkg/ghost.py"

    def test_a_ghost_destination_is_kept_as_memory_not_ticketed(self) -> None:
        row = _row(destination=self.GHOST)
        batch = PromotionBatch()

        outcomes = file_core_gap_tickets(umbrella_url=UMBRELLA, batch=batch)

        assert outcomes == []
        assert batch.pending == []
        row.refresh_from_db()
        assert row.disposition == ConsolidatedMemory.Disposition.USER_SPECIFIC_KEEP

    def test_a_stranded_ghost_row_is_held_at_the_promotion_chokepoint(self) -> None:
        # The needs_ticket() drain promotes rows a PRIOR pass classified WITHOUT
        # re-running the classifier, so triage alone would let already-recorded ghosts
        # through and the fix would never reach the live backlog.
        row = _row(destination=self.GHOST)
        row.classify_core_gap()
        batch = PromotionBatch()

        outcomes = file_core_gap_tickets(umbrella_url=UMBRELLA, batch=batch)

        assert len(outcomes) == 1
        assert outcomes[0].filed is False
        assert outcomes[0].withheld is True
        assert "ghost_pkg" in outcomes[0].reason
        assert batch.pending == []

    def test_a_stranded_ghost_row_is_classified_as_memory_once(self) -> None:
        row = _row(destination=self.GHOST)
        row.classify_core_gap()

        outcomes = file_core_gap_tickets(umbrella_url=UMBRELLA, batch=PromotionBatch())

        row.refresh_from_db()
        assert outcomes[0].withheld is True
        assert row.disposition == ConsolidatedMemory.Disposition.USER_SPECIFIC_KEEP
        assert not ConsolidatedMemory.objects.needs_ticket().filter(pk=row.pk).exists()

    def test_a_stranded_row_uses_its_cited_path_at_the_promotion_chokepoint(self) -> None:
        row = _row(destination="unknown location")
        row.verified_citation = "Observed in src/teatree/loops/dream/promote_memory.py:71"
        row.save(update_fields=["verified_citation"])
        row.classify_core_gap()
        batch = PromotionBatch()

        outcomes = file_core_gap_tickets(umbrella_url=UMBRELLA, batch=batch)

        assert outcomes[0].filed is True
        assert outcomes[0].withheld is False
        assert len(batch.pending) == 1

    def test_a_grounded_destination_outside_the_legacy_prefixes_is_still_promoted(self) -> None:
        _row(destination="evals/scenarios/rules.yaml")
        batch = PromotionBatch()

        outcomes = file_core_gap_tickets(umbrella_url=UMBRELLA, batch=batch)

        assert len(outcomes) == 1
        assert outcomes[0].filed is True
        assert len(batch.pending) == 1


@pytest.mark.django_db
class TestRetirementEvidence:
    def test_a_vanished_candidate_keeps_its_file(self, tmp_path: Path) -> None:
        source = tmp_path / "lesson.md"
        source.write_text("owner's lesson")
        row = _row(source_files=[str(source)])
        row.mark_ticketed("https://example.test/issues/1")

        def resolved(scanned: ConsolidatedMemory) -> bool:
            ConsolidatedMemory.objects.filter(pk=scanned.pk).delete()
            return True

        with patch("teatree.memory_audit.discover_memory_dirs", return_value=[tmp_path]):
            assert retire_resolved_memories(_fake_host(), is_resolved=resolved) == []
        assert source.read_text() == "owner's lesson"

    @pytest.mark.parametrize(
        "change",
        [
            {"verified_citation": "   "},
            {"status": ConsolidatedMemory.Status.CANDIDATE},
            {"status": ConsolidatedMemory.Status.SUPERSEDED},
            {"is_binding": True},
            {"source_files": ["new-membership.md"]},
            {"ticket_url": "https://example.test/issues/2"},
            {"disposition": ConsolidatedMemory.Disposition.CORE_GAP_NEEDS_TICKET},
        ],
    )
    def test_retirement_keeps_the_file_when_evidence_changes_during_the_read(
        self,
        tmp_path: Path,
        change: dict,
    ) -> None:
        source = tmp_path / "lesson.md"
        source.write_text("a lesson that belongs to the owner")
        row = _row(source_files=[str(source)])
        row.mark_verified("a checked citation")
        row.mark_ticketed("https://example.test/issues/1")

        def resolved(scanned: ConsolidatedMemory) -> bool:
            ConsolidatedMemory.objects.filter(pk=scanned.pk).update(**change)
            return True

        with patch("teatree.memory_audit.discover_memory_dirs", return_value=[tmp_path]):
            assert retire_resolved_memories(_fake_host(), is_resolved=resolved) == []
        assert source.read_text() == "a lesson that belongs to the owner"
        row.refresh_from_db()
        assert row.promoted_at is None
        assert row.expired_at is None
        assert all(getattr(row, field) == value for field, value in change.items())
