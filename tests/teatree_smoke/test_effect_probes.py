"""Each effect probe weighs the work that was waiting against what the automation produced, and says when that fell."""

import datetime as dt
import os
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from django.utils import timezone

from teatree import paths
from teatree.core.answering.appliers import APPLY_FAILED_AUDIT_ACTION
from teatree.core.factory.health_signal import HealthSignal
from teatree.core.models import (
    ConsolidatedMemory,
    DeferredQuestion,
    EvalRunRecord,
    EvalVerdict,
    KnownIssue,
    Loop,
    Prompt,
    Session,
    Task,
    Ticket,
)
from teatree.core.models.deferred_question import DeferredQuestionAudit
from teatree.core.models.dream_run_marker import DreamRunMarker
from teatree.loops.tick_outcome import silence_fingerprint
from teatree.smoke import smoke_rubric
from teatree.smoke.effect_probes import (
    MarkerProbes,
    admin_cards_reach_slack,
    card_answers_applied,
    dispatch_claims_waiting_work,
    dream_lessons_reach_a_card,
    evals_measure_the_running_commit,
    merge_requests_cared_for,
    phase_task_queued,
    worker_heartbeat_fresh,
)
from teatree.smoke.effect_window import EffectWindow
from teatree.types import AdminCardKind
from teatree.utils.django_db.backup import BACKUP_DIR_NAMESPACE
from tests._backup_artifacts import backup_artifact

pytestmark = pytest.mark.django_db

NOW = timezone.now()
WINDOW = EffectWindow(NOW, NOW - dt.timedelta(hours=2))
SHA = "d" * 40


def _waiting_lesson() -> None:
    ConsolidatedMemory.objects.create(
        cluster_key="gap-1",
        source_files=["feedback_gap.md"],
        is_binding=False,
        member_count=1,
        max_member_weight=90,
        rule="Run the gate before any push.",
        durable_destination="skills/ship/SKILL.md",
        verified_citation="pushed without the gate",
    ).classify_core_gap()


def _digest(*, posted: bool, at: dt.datetime) -> None:
    DeferredQuestion.objects.create(
        question="Shall I turn these new lessons into work?",
        dedupe_marker=f"{AdminCardKind.DREAM_LESSON}1",
        slack_ts="1700000000.000100" if posted else "",
        created_at=at,
    )


class TestDream:
    def test_lessons_waiting_with_no_digest_card_after_a_pass_is_red(self) -> None:
        DreamRunMarker.objects.mark_succeeded(NOW - dt.timedelta(hours=7))
        _waiting_lesson()

        result = dream_lessons_reach_a_card(WINDOW)

        assert result.result == smoke_rubric.FAILED
        assert "1 lessons waiting" in result.evidence
        assert "before the deploy" in result.evidence

    def test_a_digest_card_that_never_reached_slack_is_still_red(self) -> None:
        DreamRunMarker.objects.mark_succeeded(NOW - dt.timedelta(hours=7))
        _waiting_lesson()
        _digest(posted=False, at=NOW - dt.timedelta(hours=6))

        assert dream_lessons_reach_a_card(WINDOW).result == smoke_rubric.FAILED

    def test_a_posted_digest_card_is_the_effect(self) -> None:
        DreamRunMarker.objects.mark_succeeded(NOW - dt.timedelta(hours=7))
        _waiting_lesson()
        _digest(posted=True, at=NOW - dt.timedelta(hours=6))

        assert dream_lessons_reach_a_card(WINDOW).result == smoke_rubric.WORKED

    def test_nothing_waiting_after_a_pass_worked(self) -> None:
        DreamRunMarker.objects.mark_succeeded(NOW - dt.timedelta(hours=7))

        assert dream_lessons_reach_a_card(WINDOW).result == smoke_rubric.WORKED

    def test_future_pass_or_digest_cannot_clear_a_waiting_lesson(self) -> None:
        _waiting_lesson()
        _digest(posted=True, at=NOW + dt.timedelta(hours=1))
        DreamRunMarker.objects.mark_succeeded(NOW - dt.timedelta(hours=1))

        assert dream_lessons_reach_a_card(WINDOW).result == smoke_rubric.FAILED
        DreamRunMarker.objects.mark_succeeded(NOW + dt.timedelta(hours=1))
        assert "no dream pass in its window" in dream_lessons_reach_a_card(WINDOW).evidence

    def test_no_pass_in_the_window_is_red(self) -> None:
        DreamRunMarker.objects.mark_succeeded(NOW - dt.timedelta(days=3))

        result = dream_lessons_reach_a_card(WINDOW)

        assert result.result == smoke_rubric.FAILED
        assert "no dream pass in its window" in result.evidence


def _full_run(verdicts: dict[str, str]) -> None:
    run = EvalRunRecord.objects.create(model="m", suite=f"{EvalRunRecord.FULL_SUITE_PREFIX}1", git_sha=SHA)
    for name, verdict in verdicts.items():
        run.record_scenario(scenario_name=name, verdict=verdict)


class TestEvals:
    @pytest.fixture(autouse=True)
    def _image_commit(self) -> Iterator[None]:
        with patch("teatree.smoke.effect_probes.current_generation", return_value=SHA):
            yield

    def test_a_whole_green_run_on_the_running_commit_worked(self) -> None:
        _full_run({"alpha": EvalVerdict.PASS, "beta": EvalVerdict.PASS})

        assert evals_measure_the_running_commit(WINDOW).result == smoke_rubric.WORKED

    def test_a_broken_eval_is_red(self) -> None:
        _full_run({"alpha": EvalVerdict.PASS, "beta": EvalVerdict.FAIL})

        result = evals_measure_the_running_commit(WINDOW)

        assert result.result == smoke_rubric.FAILED
        assert "1 failed" in result.evidence

    def test_a_run_that_skipped_scenarios_is_red(self) -> None:
        _full_run({"alpha": EvalVerdict.PASS, "beta": EvalVerdict.SKIP})

        result = evals_measure_the_running_commit(WINDOW)

        assert result.result == smoke_rubric.FAILED
        assert "graded 1 of 2" in result.evidence

    def test_no_run_on_the_running_commit_is_red(self) -> None:
        assert evals_measure_the_running_commit(WINDOW).result == smoke_rubric.FAILED


class TestAdminCards:
    def test_a_card_left_off_slack_for_half_an_hour_is_red(self) -> None:
        DeferredQuestion.objects.create(question="May I?", created_at=NOW - dt.timedelta(hours=1))

        result = admin_cards_reach_slack(WINDOW)

        assert result.result == smoke_rubric.FAILED
        assert "1 older than 30 minutes never posted" in result.evidence

    def test_posted_cards_worked(self) -> None:
        DeferredQuestion.objects.create(
            question="May I?", created_at=NOW - dt.timedelta(hours=1), slack_ts="1700000000.000100"
        )

        assert admin_cards_reach_slack(WINDOW).result == smoke_rubric.WORKED


@pytest.fixture
def _loops_on() -> Iterator[None]:
    with patch("teatree.smoke.effect_probes.loop_admits", return_value=True):
        yield


def _ticked(name: str, at: dt.datetime) -> None:
    prompt, _ = Prompt.objects.get_or_create(name=name, defaults={"body": "tick"})
    Loop.objects.update_or_create(
        name=name, defaults={"prompt": prompt, "script": "", "delay_seconds": 86400, "enabled": True}
    )
    Loop.objects.filter(name=name).update(last_attempt_at=at)


@pytest.mark.usefixtures("_loops_on")
class TestScheduledLoop:
    probe = staticmethod(phase_task_queued("news", "scanning_news"))

    def test_a_loop_that_did_not_tick_in_its_window_is_red_even_with_no_silent_row(self) -> None:
        _ticked("news", NOW - dt.timedelta(days=3))

        result = self.probe(WINDOW)

        assert result.result == smoke_rubric.FAILED
        assert "no tick of news" in result.evidence

    def test_a_future_tick_does_not_prove_the_loop_ran(self) -> None:
        _ticked("news", NOW + dt.timedelta(hours=1))

        assert self.probe(WINDOW).result == smoke_rubric.FAILED

    def test_tasks_after_the_observation_time_are_excluded(self) -> None:
        _ticked("news", NOW - dt.timedelta(hours=1))
        ticket = Ticket.objects.create(overlay="acme", issue_url="news-local://future")
        session = Session.objects.create(ticket=ticket, agent_id="news-acme")
        task = Task.objects.create(ticket=ticket, session=session, phase="scanning_news")
        Task.objects.filter(pk=task.pk).update(created_at=NOW + dt.timedelta(hours=1))

        assert "0 scanning_news tasks queued" in self.probe(WINDOW).evidence

    def test_a_silent_tick_is_red(self) -> None:
        _ticked("news", NOW - dt.timedelta(hours=1))
        KnownIssue.objects.record_reactive(
            HealthSignal(
                fingerprint=silence_fingerprint("news"),
                severity=KnownIssue.Severity.WARNING,
                kind="loop_silent",
                summary="silent",
            )
        )

        assert self.probe(WINDOW).result == smoke_rubric.FAILED

    def test_a_queued_task_in_the_window_worked(self) -> None:
        _ticked("news", NOW - dt.timedelta(hours=1))
        ticket = Ticket.objects.create(overlay="acme", issue_url="news-local://acme")
        session = Session.objects.create(ticket=ticket, agent_id="news-acme")
        task = Task.objects.create(ticket=ticket, session=session, phase="scanning_news")
        Task.objects.filter(pk=task.pk).update(created_at=NOW)

        result = self.probe(WINDOW)

        assert result.result == smoke_rubric.WORKED
        assert "1 scanning_news tasks queued" in result.evidence


@pytest.mark.usefixtures("_loops_on")
class TestBackup:
    def test_a_fresh_non_empty_snapshot_worked(self, tmp_path: Path) -> None:
        backup_artifact(tmp_path / BACKUP_DIR_NAMESPACE, NOW - dt.timedelta(hours=8))
        with patch.object(paths, "DATA_DIR", tmp_path):
            assert MarkerProbes.backup_written(WINDOW).result == smoke_rubric.WORKED

    def test_a_future_backup_does_not_prove_a_snapshot_was_written(self, tmp_path: Path) -> None:
        backup_artifact(tmp_path / BACKUP_DIR_NAMESPACE, NOW + dt.timedelta(hours=1))
        with patch.object(paths, "DATA_DIR", tmp_path):
            assert MarkerProbes.backup_written(WINDOW).result == smoke_rubric.FAILED

    def test_a_directory_with_a_backup_filename_is_not_a_snapshot(self, tmp_path: Path) -> None:
        path = backup_artifact(tmp_path / BACKUP_DIR_NAMESPACE, NOW - dt.timedelta(hours=1))
        path.unlink()
        path.mkdir()
        with patch.object(paths, "DATA_DIR", tmp_path):
            assert MarkerProbes.backup_written(WINDOW).result == smoke_rubric.FAILED

    def test_a_disappearing_backup_fails_the_probe(self, tmp_path: Path) -> None:
        selected = backup_artifact(tmp_path / BACKUP_DIR_NAMESPACE, NOW - dt.timedelta(hours=1))
        stat = Path.stat

        def prune_at_stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if path == selected:
                selected.unlink(missing_ok=True)
            return stat(path, follow_symlinks=follow_symlinks)

        with patch.object(paths, "DATA_DIR", tmp_path), patch.object(Path, "stat", prune_at_stat):
            assert MarkerProbes.backup_written(WINDOW).result == smoke_rubric.FAILED

    def test_an_old_snapshot_is_red(self, tmp_path: Path) -> None:
        backup_artifact(tmp_path / BACKUP_DIR_NAMESPACE, NOW - dt.timedelta(days=3))
        with patch.object(paths, "DATA_DIR", tmp_path):
            assert MarkerProbes.backup_written(WINDOW).result == smoke_rubric.FAILED

    def test_an_empty_snapshot_is_red(self, tmp_path: Path) -> None:
        backup_artifact(tmp_path / BACKUP_DIR_NAMESPACE, NOW - dt.timedelta(hours=8), body=b"")
        with patch.object(paths, "DATA_DIR", tmp_path):
            assert MarkerProbes.backup_written(WINDOW).result == smoke_rubric.FAILED

    def test_an_empty_newest_snapshot_is_red_even_with_an_earlier_copy_in_the_window(self, tmp_path: Path) -> None:
        backups = tmp_path / BACKUP_DIR_NAMESPACE
        backup_artifact(backups, NOW - dt.timedelta(hours=8))
        backup_artifact(backups, NOW - dt.timedelta(hours=1), body=b"")

        with patch.object(paths, "DATA_DIR", tmp_path):
            assert MarkerProbes.backup_written(WINDOW).result == smoke_rubric.FAILED


class TestEffectProbes:
    def test_offset_evidence_is_printed_at_its_utc_instant(self) -> None:
        local = NOW.astimezone(dt.timezone(dt.timedelta(hours=3)))

        assert WINDOW.side(local) == WINDOW.side(NOW)

    def test_a_source_checkout_has_no_commit_to_measure(self) -> None:
        with patch("teatree.smoke.effect_probes.current_generation", return_value=""):
            assert evals_measure_the_running_commit(WINDOW).result == smoke_rubric.NOT_TESTABLE

    @pytest.mark.usefixtures("_loops_on")
    def test_future_claim_does_not_clear_a_stalled_dispatch(self) -> None:
        ticket = Ticket.objects.create(overlay="acme", issue_url="news-local://dispatch")
        session = Session.objects.create(ticket=ticket, agent_id="news-acme")
        Task.objects.create(ticket=ticket, session=session, phase="coding", admitted_at=NOW - dt.timedelta(hours=4))
        Task.objects.create(ticket=ticket, session=session, phase="planning", claimed_at=NOW + dt.timedelta(hours=1))

        assert dispatch_claims_waiting_work(WINDOW).result == smoke_rubric.FAILED

    def test_a_future_card_and_its_audit_are_excluded_from_the_observed_day(self) -> None:
        future = NOW + dt.timedelta(hours=1)
        card = DeferredQuestion.objects.create(question="May I?", created_at=future, applied_at=future, slack_ts="17.1")
        DeferredQuestionAudit.objects.create(question=card, action=APPLY_FAILED_AUDIT_ACTION, resolved_at=future)

        assert "0 admin cards posted" in admin_cards_reach_slack(WINDOW).evidence
        result = card_answers_applied(WINDOW)
        assert result.result == smoke_rubric.WORKED
        assert "0 card answers applied" in result.evidence

    def test_no_open_own_merge_request_leaves_merge_request_care_not_testable(self) -> None:
        assert merge_requests_cared_for(WINDOW).result == smoke_rubric.NOT_TESTABLE


class TestWorkerHeartbeat:
    def test_a_recent_heartbeat_worked(self, tmp_path: Path) -> None:
        (tmp_path / "worker-health").write_text(f"epoch={int(NOW.timestamp())}\nadmission=open\n", "ascii")
        with patch("teatree.smoke.effect_probes.heartbeat_dir", return_value=tmp_path):
            assert worker_heartbeat_fresh(WINDOW).result == smoke_rubric.WORKED

    @pytest.mark.parametrize("epoch", [str(int(NOW.timestamp()) + 600), "9" * 40], ids=["future", "overflow"])
    def test_an_impossible_heartbeat_is_red(self, tmp_path: Path, epoch: str) -> None:
        (tmp_path / "worker-health").write_text(f"epoch={epoch}\nadmission=open\n", "ascii")
        with patch("teatree.smoke.effect_probes.heartbeat_dir", return_value=tmp_path):
            assert worker_heartbeat_fresh(WINDOW).result == smoke_rubric.FAILED

    def test_a_missing_heartbeat_is_red(self, tmp_path: Path) -> None:
        with patch("teatree.smoke.effect_probes.heartbeat_dir", return_value=tmp_path):
            assert worker_heartbeat_fresh(WINDOW).result == smoke_rubric.FAILED
