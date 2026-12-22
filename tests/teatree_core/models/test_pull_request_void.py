import pytest
from django.test import TestCase
from django_fsm import TransitionNotAllowed

from teatree.core.models import PullRequest, Ticket
from tests.factories import merge_void

_SLUG = "example-org/example-repo"


def _merged_row(pr_id: int = 41, *, slug: str = _SLUG) -> PullRequest:
    ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.MERGED)
    return PullRequest.objects.create(
        ticket=ticket,
        overlay="t3-teatree",
        url=f"https://gitlab.com/{slug}/-/merge_requests/{pr_id}",
        repo=slug,
        iid=str(pr_id),
        state=PullRequest.State.MERGED,
    )


def _voided_row(pr_id: int = 41) -> PullRequest:
    row = _merged_row(pr_id)
    merge_void(slug=_SLUG.upper(), pr_id=pr_id)
    row.void_merge()
    row.save(update_fields=["state"])
    return row


class TestPullRequestVoidMerge(TestCase):
    def test_a_recorded_void_closes_the_merged_row(self) -> None:
        row = _voided_row()

        row.refresh_from_db()
        assert row.state == PullRequest.State.CLOSED

    def test_refuses_without_a_void_for_this_pr(self) -> None:
        row = _merged_row()
        merge_void(slug=_SLUG, pr_id=42)
        merge_void(slug=_SLUG, pr_id=41, host_kind="github")

        with pytest.raises(TransitionNotAllowed):
            row.void_merge()

        assert row.state == PullRequest.State.MERGED

    def test_record_forge_merge_leaves_a_voided_pr_closed(self) -> None:
        voided = _voided_row()
        other = _merged_row(42)
        other.state = PullRequest.State.OPEN
        other.save()

        assert PullRequest.objects.record_forge_merge(slug=_SLUG, pr_id=41) == 0
        assert PullRequest.objects.record_forge_merge(slug=_SLUG, pr_id=42) == 1

        voided.refresh_from_db()
        assert voided.state == PullRequest.State.CLOSED


class TestGeneralConvergencePreservesNativeVoids(TestCase):
    def test_a_voided_live_row_is_excluded_in_dry_run_and_apply(self) -> None:
        voided = _voided_row()
        PullRequest.objects.filter(pk=voided.pk).update(state=PullRequest.State.OPEN)
        other = _merged_row(42)
        PullRequest.objects.filter(pk=other.pk).update(state=PullRequest.State.OPEN)

        def read(_url: str) -> str:
            return "merged"

        assert PullRequest.objects.reconcile_forge_states(read_state=read, dry_run=True) == 1
        voided.refresh_from_db()
        other.refresh_from_db()
        assert (voided.state, other.state) == (PullRequest.State.OPEN, PullRequest.State.OPEN)

        assert PullRequest.objects.reconcile_forge_states(read_state=read) == 1
        voided.refresh_from_db()
        other.refresh_from_db()
        assert (voided.state, other.state) == (PullRequest.State.OPEN, PullRequest.State.MERGED)

    def test_a_void_recorded_during_the_forge_read_still_prevents_settlement(self) -> None:
        row = _merged_row()
        PullRequest.objects.filter(pk=row.pk).update(state=PullRequest.State.OPEN)

        def read(_url: str) -> str:
            merge_void(slug=_SLUG.upper(), pr_id=41)
            return "merged"

        assert PullRequest.objects.filter(pk=row.pk).reconcile_forge_states(read_state=read) == 0
        row.refresh_from_db()
        assert row.state == PullRequest.State.OPEN

    def test_a_close_recorded_during_the_read_is_not_overwritten(self) -> None:
        row = _merged_row()
        PullRequest.objects.filter(pk=row.pk).update(state=PullRequest.State.OPEN)

        def read(_url: str) -> str:
            PullRequest.objects.filter(pk=row.pk).update(state=PullRequest.State.CLOSED)
            return "merged"

        assert PullRequest.objects.filter(pk=row.pk).reconcile_forge_states(read_state=read) == 0
        row.refresh_from_db()
        assert row.state == PullRequest.State.CLOSED

    def test_a_reference_changed_during_the_read_does_not_inherit_the_old_fact(self) -> None:
        row = _merged_row()
        PullRequest.objects.filter(pk=row.pk).update(state=PullRequest.State.OPEN)
        replacement_url = f"https://gitlab.com/{_SLUG}/-/merge_requests/43"

        def read(_url: str) -> str:
            PullRequest.objects.filter(pk=row.pk).update(iid="43", url=replacement_url)
            return "merged"

        assert PullRequest.objects.filter(pk=row.pk).reconcile_forge_states(read_state=read) == 0
        row.refresh_from_db()
        assert (row.state, row.iid, row.url) == (PullRequest.State.OPEN, "43", replacement_url)


class TestLandedConvergenceKeepsClosedRows(TestCase):
    def test_a_closed_record_does_not_abort_a_live_record_of_the_same_reference(self) -> None:
        closed = _merged_row()
        PullRequest.objects.filter(pk=closed.pk).update(state=PullRequest.State.CLOSED)
        live = _merged_row(42)
        PullRequest.objects.filter(pk=live.pk).update(
            state=PullRequest.State.OPEN,
            iid="41",
            url=f"https://gitlab.com/{_SLUG}/-/merge_requests/41?legacy-copy=1",
        )

        assert PullRequest.objects.record_forge_merge(slug=_SLUG, pr_id=41) == 1

        closed.refresh_from_db()
        live.refresh_from_db()
        assert closed.state == PullRequest.State.CLOSED
        assert live.state == PullRequest.State.MERGED
