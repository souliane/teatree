"""A tick retires obsolete reviews before their seats can be reused."""

import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db.models import QuerySet
from django.utils import timezone

from teatree.core.modelkit.forge_merge_state import PrMergeState
from teatree.core.modelkit.phases import CheapClass
from teatree.core.models import AutoReviewDispatch, MRReviewLock, PullRequest, Task, TaskAttempt, Ticket
from teatree.core.models.review_target import review_target_for_task
from teatree.core.models.usage_window_state import ADMISSION_HELD_PREFIX
from teatree.loop.tick import TickRequest, run_tick

URL = "https://gitlab.example.test/demo/repo/-/merge_requests/42"
OLD_HEAD = "a" * 40
NEW_HEAD = "b" * 40


def review() -> Task:
    dispatch = AutoReviewDispatch.enqueue(
        slug="demo/repo", pr_id=42, pr_url=URL, head_sha=OLD_HEAD, overlay="t3-teatree"
    )
    assert dispatch is not None
    assert dispatch.task is not None
    task = dispatch.task
    Task.objects.filter(pk=task.pk).update(admitted_at=timezone.now())
    task.refresh_from_db()
    return task


def _runs(task: Task) -> QuerySet[TaskAttempt]:
    return task.attempts.exclude(error__startswith=ADMISSION_HELD_PREFIX)


def tick(tmp_path: Path) -> None:
    with patch("teatree.loop.tick_recovery._recovery_prelude_due", return_value=False):
        report = run_tick(TickRequest(scanners=[]), statusline_path=tmp_path / "statusline", colorize=False)
    assert not report.errors


class TestStaleReviewSeats:
    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("change", "kind", "reason"),
        [
            ("head", "head_superseded", "head"),
            ("closed", "superseded", "closed"),
            ("merged", "superseded", "merged"),
            ("finished", "issue_closed", "finished"),
            ("expired", "lease_expired", "lease"),
        ],
    )
    def test_next_tick_retires_stale_review(
        self, change: str, kind: str, reason: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        task = review()
        head, state = OLD_HEAD, "opened"
        if change == "head":
            head = NEW_HEAD
        elif change in {"closed", "merged"}:
            state = change.upper()  # the GitLab and GitHub backends answer in upper case
        elif change == "finished":
            Ticket.objects.filter(pk=task.ticket_id).update(state=Ticket.State.DELIVERED)
        elif change == "expired":
            Task.objects.filter(pk=task.pk).update(
                status=Task.Status.CLAIMED,
                lease_expires_at=timezone.now() - dt.timedelta(seconds=1),
                claimed_by="fake-worker",
            )
        backend = SimpleNamespace(
            fetch_live_head_sha=lambda **_: head,
            fetch_pr_merge_state=lambda **_: SimpleNamespace(state=state),
        )
        monkeypatch.setattr("teatree.core.merge.ci_rollup._code_host_for", lambda *_args, **_kwargs: backend)
        tick(tmp_path)
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert task.failure_kind == kind
        assert reason in task.failure_reason
        assert task.attempts.filter(error=task.failure_reason).count() == 1
        assert Task.objects.cheap_class_occupancy(CheapClass.REVIEW) == 0
        tick(tmp_path)
        assert _runs(task).count() == 1

    @pytest.mark.django_db
    @pytest.mark.parametrize("condition", ["live", "unknown", "head", "closed", "merged", "finished"])
    def test_tick_keeps_live_or_validly_claimed_review(
        self, condition: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        task = review()
        if condition in {"head", "closed", "merged", "finished"}:
            Task.objects.filter(pk=task.pk).update(
                status=Task.Status.CLAIMED,
                lease_expires_at=timezone.now() + dt.timedelta(minutes=5),
                claimed_by="fake-worker",
            )
        if condition == "finished":
            Ticket.objects.filter(pk=task.ticket_id).update(state=Ticket.State.DELIVERED)
        backend = SimpleNamespace(
            fetch_live_head_sha=lambda **_: (
                NEW_HEAD if condition == "head" else ("" if condition == "unknown" else OLD_HEAD)
            ),
            fetch_pr_merge_state=lambda **_: SimpleNamespace(
                state=condition if condition in {"closed", "merged"} else ""
            ),
        )
        monkeypatch.setattr("teatree.core.merge.ci_rollup._code_host_for", lambda *_args, **_kwargs: backend)
        before = Task.objects.filter(pk=task.pk).values().get()
        tick(tmp_path)
        assert Task.objects.filter(pk=task.pk).values().get() == before
        assert not _runs(task).exists()

    @pytest.mark.django_db
    def test_tick_keeps_a_review_whose_recorded_head_is_a_short_sha_of_the_live_head(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        task = review()
        AutoReviewDispatch.objects.filter(task=task).update(head_sha=OLD_HEAD[:10])
        backend = SimpleNamespace(
            fetch_live_head_sha=lambda **_: OLD_HEAD,
            fetch_pr_merge_state=lambda **_: SimpleNamespace(state="opened"),
        )
        monkeypatch.setattr("teatree.core.merge.ci_rollup._code_host_for", lambda *_args, **_kwargs: backend)
        before = Task.objects.filter(pk=task.pk).values().get()
        tick(tmp_path)
        assert Task.objects.filter(pk=task.pk).values().get() == before
        assert not _runs(task).exists()

    @pytest.mark.django_db
    @pytest.mark.parametrize("head", [NEW_HEAD[:10], f"{OLD_HEAD}-invalid"], ids=["abbreviated", "nonhex"])
    def test_tick_keeps_a_live_review_when_the_forge_cannot_name_a_full_head(
        self, head: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        task = review()
        backend = SimpleNamespace(
            fetch_live_head_sha=lambda **_: head,
            fetch_pr_merge_state=lambda **_: SimpleNamespace(state="opened"),
        )
        monkeypatch.setattr("teatree.core.merge.ci_rollup._code_host_for", lambda *_args, **_kwargs: backend)
        before = Task.objects.filter(pk=task.pk).values().get()

        tick(tmp_path)

        assert Task.objects.filter(pk=task.pk).values().get() == before
        assert not _runs(task).exists()

    @pytest.mark.django_db
    def test_claim_during_head_probe_is_not_retired(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        task = review()

        def move_after_claim(**_: object) -> str:
            Task.objects.filter(pk=task.pk).update(
                status=Task.Status.CLAIMED,
                lease_expires_at=timezone.now() + dt.timedelta(minutes=5),
                claimed_by="fake-racing-worker",
            )
            return NEW_HEAD

        backend = SimpleNamespace(
            fetch_live_head_sha=move_after_claim,
            fetch_pr_merge_state=lambda **_: SimpleNamespace(state="opened"),
        )
        monkeypatch.setattr("teatree.core.merge.ci_rollup._code_host_for", lambda *_args, **_kwargs: backend)
        tick(tmp_path)
        task.refresh_from_db()
        assert task.status == Task.Status.CLAIMED
        assert task.claimed_by == "fake-racing-worker"
        assert not _runs(task).exists()

    @pytest.mark.django_db
    def test_review_delivered_ticket_can_still_owe_a_fresh_review(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        task = review()
        Ticket.objects.filter(pk=task.ticket_id).update(state=Ticket.State.REVIEW_DELIVERED)
        backend = SimpleNamespace(
            fetch_live_head_sha=lambda **_: OLD_HEAD,
            fetch_pr_merge_state=lambda **_: SimpleNamespace(state="opened"),
        )
        monkeypatch.setattr("teatree.core.merge.ci_rollup._code_host_for", lambda *_args, **_kwargs: backend)
        tick(tmp_path)
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert not _runs(task).exists()

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "url", ["https://github.com/demo/repo/pull/42", "https://other.example.test/demo/repo/-/merge_requests/42"]
    )
    def test_terminal_pr_on_another_host_does_not_retire_live_review(
        self, url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        task = review()
        PullRequest.objects.create(
            ticket=task.ticket, repo="demo/repo", iid="42", url=url, state=PullRequest.State.CLOSED
        )
        backend = SimpleNamespace(
            fetch_live_head_sha=lambda **_: OLD_HEAD,
            fetch_pr_merge_state=lambda **_: SimpleNamespace(state="opened"),
        )
        monkeypatch.setattr("teatree.core.merge.ci_rollup._code_host_for", lambda *_args, **_kwargs: backend)
        tick(tmp_path)
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING

    @pytest.mark.django_db
    @pytest.mark.parametrize("state", ["closed", "merged"])
    def test_issue_anchored_review_is_kept_when_its_only_recorded_pr_ended(
        self, state: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An ended PR the ticket has on record is history, not this task's target: the no-PR self-review runs."""
        unconfirmed = SimpleNamespace(fetch_pr_merge_state=lambda **_: PrMergeState(state="", merge_commit_oid=""))
        monkeypatch.setattr("teatree.core.merge.ci_rollup._code_host_for", lambda *_args, **_kwargs: unconfirmed)
        task = review()
        task.auto_review_dispatches.all().delete()
        Task.objects.filter(pk=task.pk).update(owns_phase_slot=True)
        Ticket.objects.filter(pk=task.ticket_id).update(
            issue_url="https://gitlab.example.test/demo/repo/-/issues/7",
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.TESTED,
        )
        PullRequest.objects.create(ticket=task.ticket, repo="demo/repo", iid="42", url=URL, state=state)
        tick(tmp_path)
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert not _runs(task).exists()
        assert review_target_for_task(task) is None
        tick(tmp_path)
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING

    @pytest.mark.django_db
    @pytest.mark.parametrize("state", ["closed", "merged"])
    def test_review_whose_own_dispatch_target_ended_on_record_is_retired(self, state: str, tmp_path: Path) -> None:
        task = review()
        PullRequest.objects.create(ticket=task.ticket, repo="demo/repo", iid="42", url=URL, state=state)
        tick(tmp_path)
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert task.failure_kind == "superseded"
        assert task.failure_reason == f"superseded: review merge request {state}"

    @pytest.mark.django_db
    @pytest.mark.parametrize("state", ["closed", "merged"])
    def test_review_of_a_ticket_that_is_the_ended_pr_is_retired(self, state: str, tmp_path: Path) -> None:
        task = review()
        task.auto_review_dispatches.all().delete()
        Ticket.objects.filter(pk=task.ticket_id).update(issue_url=URL, role=Ticket.Role.REVIEWER)
        PullRequest.objects.create(ticket=task.ticket, repo="demo/repo", iid="42", url=URL, state=state)
        tick(tmp_path)
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert task.failure_kind == "superseded"

    @pytest.mark.django_db
    @pytest.mark.parametrize("newer_lock", [False, True])
    def test_retiring_old_head_frees_only_its_own_review_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, newer_lock: bool
    ) -> None:
        task = review()
        lock = MRReviewLock.objects.get(slug="demo/repo", pr_id=42)
        if newer_lock:
            MRReviewLock.objects.filter(pk=lock.pk).update(deadline=timezone.now() - dt.timedelta(seconds=1))
            replacement = AutoReviewDispatch.enqueue(
                slug="demo/repo", pr_id=42, head_sha=NEW_HEAD, pr_url=URL, overlay="t3-teatree"
            )
            assert replacement is not None
            assert replacement.task is not None
            Task.objects.filter(pk=replacement.task_id).update(
                status=Task.Status.CLAIMED, lease_expires_at=timezone.now() + dt.timedelta(minutes=5)
            )
        backend = SimpleNamespace(
            fetch_live_head_sha=lambda **_: NEW_HEAD,
            fetch_pr_merge_state=lambda **_: SimpleNamespace(state="opened"),
        )
        monkeypatch.setattr("teatree.core.merge.ci_rollup._code_host_for", lambda *_args, **_kwargs: backend)
        tick(tmp_path)
        dispatch = task.auto_review_dispatches.get()
        assert dispatch.state == AutoReviewDispatch.State.SUPERSEDED
        lock.refresh_from_db()
        assert lock.state == (MRReviewLock.State.REVIEW_DISPATCHED if newer_lock else MRReviewLock.State.RESOLVED)

    @pytest.mark.django_db
    def test_live_review_probe_uses_its_actual_forge_host(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        task = review()
        observed = []
        backend = SimpleNamespace(
            fetch_live_head_sha=lambda **_: OLD_HEAD,
            fetch_pr_merge_state=lambda **_: SimpleNamespace(state="opened"),
        )

        def resolve(kind: str, slug: str, *, url: str = "", base_url: str = ""):
            observed.append((kind, slug, url))
            return backend

        monkeypatch.setattr("teatree.core.merge.ci_rollup._code_host_for", resolve)
        tick(tmp_path)
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert observed == [("gitlab", "demo/repo", URL)]

    @pytest.mark.django_db
    @pytest.mark.parametrize("safety", ["executing", "renewed"])
    def test_expired_lease_sweep_keeps_an_executing_or_renewed_claim(
        self, safety: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        task = review()
        Task.objects.filter(pk=task.pk).update(
            status=Task.Status.CLAIMED, lease_expires_at=timezone.now() - dt.timedelta(seconds=1)
        )

        def check_owner(*_args, **_kwargs):
            if safety == "renewed":
                Task.objects.filter(pk=task.pk).update(lease_expires_at=timezone.now() + dt.timedelta(minutes=5))
            return safety == "executing"

        monkeypatch.setattr("teatree.core.review.stale_tasks.owner_is_executing", check_owner)
        tick(tmp_path)
        task.refresh_from_db()
        assert task.status == Task.Status.CLAIMED
        assert not _runs(task).exists()

    @pytest.mark.django_db
    def test_expired_review_can_rearm_the_same_head_within_its_retry_budget(self, tmp_path: Path) -> None:
        task = review()
        Task.objects.filter(pk=task.pk).update(
            status=Task.Status.CLAIMED, lease_expires_at=timezone.now() - dt.timedelta(seconds=1)
        )
        tick(tmp_path)
        replacement = AutoReviewDispatch.enqueue(
            slug="demo/repo", pr_id=42, head_sha=OLD_HEAD, pr_url=URL, overlay="t3-teatree"
        )
        assert replacement is not None
        assert replacement.task_id != task.pk
        assert replacement.task.status == Task.Status.PENDING
        assert replacement.attempts == 2
