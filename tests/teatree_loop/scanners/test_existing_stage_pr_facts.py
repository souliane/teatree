"""Recorded PR facts share the existing board pass and persistent scan cursor."""

import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.db import connection
from django.test import TransactionTestCase

from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import PrOpenState
from teatree.core.models import Loop, MergeVoid, PullRequest, ScanCursor, Task, Ticket
from teatree.loop.scanners.board_reconcile import BoardReconcileScanner, reconcile_board
from teatree.loop.scanners.board_reconcile_report import BoardAction
from teatree.loop.scanners.scan_deadline import scanner_deadline
from teatree.loops.housekeeping.loop import MINI_LOOP


def _row(iid: int, *, overlay: str = "t3-teatree", state: str = "ignored") -> PullRequest:
    ticket = Ticket.objects.create(overlay=overlay, state=state)
    return PullRequest.objects.create(
        ticket=ticket,
        overlay=overlay,
        repo="example-org/example-repo",
        iid=str(iid),
        url=f"https://gitlab.com/example-org/example-repo/-/merge_requests/{iid}",
        state=PullRequest.State.OPEN,
    )


class TestExistingReconciliationFacts(TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.overlays = patch("teatree.core.overlay_loader.get_all_overlays", return_value={})
        self.overlays.start()
        self.addCleanup(self.overlays.stop)

    def test_existing_stage_reads_recorded_rows_without_ticket_or_intake_filters(self) -> None:
        rows = [_row(1), _row(2, state="review_delivered"), _row(3, state="ignored")]
        before = list(Ticket.objects.order_by("pk").values("id", "state", "extra"))
        counts = (Task.objects.count(), MergeVoid.objects.count())
        states = {rows[0].url: "merged", rows[1].url: "closed", rows[2].url: "unknown"}
        in_transactions = []

        def read(url: str) -> str:
            in_transactions.append(connection.in_atomic_block)
            return states.get(url, "unknown")

        with patch("teatree.loop.scanners.board_reconcile.pr_open_state", read):
            BoardReconcileScanner(overlay_name="t3-teatree").scan()

        assert list(PullRequest.objects.order_by("pk").values_list("state", flat=True)) == [
            PullRequest.State.MERGED,
            PullRequest.State.CLOSED,
            PullRequest.State.OPEN,
        ]
        assert in_transactions == [False, False, False]
        assert list(Ticket.objects.order_by("pk").values("id", "state", "extra")) == before
        assert (Task.objects.count(), MergeVoid.objects.count()) == counts

    def test_cursor_survives_restart_and_unknown_reads_do_not_starve_later_rows(self) -> None:
        rows = [_row(iid) for iid in range(1, 34)]
        calls = []

        def read(url: str) -> str:
            calls.append(url)
            return "merged" if url == rows[-1].url else "unknown"

        with patch("teatree.loop.scanners.board_reconcile.pr_open_state", read):
            BoardReconcileScanner(overlay_name="t3-teatree").scan()
            assert 0 < len(calls) <= 32
            assert rows[-1].url not in calls
            assert ScanCursor.objects.filter(scope="board_reconcile:pr_facts:t3-teatree").exists()
            BoardReconcileScanner(overlay_name="t3-teatree").scan()

        rows[-1].refresh_from_db()
        assert rows[-1].state == PullRequest.State.MERGED
        assert len(calls) <= 64
        assert "forge_probe_attempted_at" not in {field.name for field in PullRequest._meta.fields}

    def test_outage_reuses_one_existing_overlay_job_without_ticket_or_other_loop_writes(self) -> None:
        row = _row(1, state="work_started")
        names = ("issue_implementer", "dispatch", "dream", "directive_loop")
        for name in names:
            Loop.objects.update_or_create(name=name, defaults={"enabled": False})
        loops = list(Loop.objects.filter(name__in=names).order_by("name").values("id", "name", "enabled"))
        before = list(Ticket.objects.values("id", "state", "extra"))
        with (
            patch(
                "teatree.core.mode_resolution.resolve_active_mode", return_value=SimpleNamespace(name="token-outage")
            ),
            patch("teatree.loop.global_scanner_factories._resolve_t3_repo", return_value=Path("/srv/teatree")),
            patch("teatree.loop.scanners.board_reconcile.pr_open_state", return_value="merged"),
        ):
            jobs = MINI_LOOP.build_jobs(backends=[OverlayBackends(name="t3-teatree")])
            facts = [job for job in jobs if job.scanner.name == "board_reconcile"]
            assert len(facts) == 1
            assert {job.scanner.name for job in jobs} <= {"board_reconcile", "ratchet_staleness"}
            assert facts[0].overlay == "t3-teatree"
            facts[0].scanner.scan()

        row.refresh_from_db()
        assert row.state == PullRequest.State.MERGED
        assert list(Ticket.objects.values("id", "state", "extra")) == before
        assert list(Loop.objects.filter(name__in=names).order_by("name").values("id", "name", "enabled")) == loops
        assert not Task.objects.exists()

    def test_overlay_scope_does_not_read_another_pool(self) -> None:
        row = _row(1)
        other = _row(2, overlay="another-overlay")
        calls = []
        with patch(
            "teatree.loop.scanners.board_reconcile.pr_open_state", side_effect=lambda url: calls.append(url) or "closed"
        ):
            BoardReconcileScanner(overlay_name="t3-teatree").scan()
        row.refresh_from_db()
        other.refresh_from_db()
        assert row.state == PullRequest.State.CLOSED
        assert other.state == PullRequest.State.OPEN
        assert calls == [row.url]

    def test_dry_run_changes_neither_facts_nor_cursor(self) -> None:
        row = _row(1)
        with patch("teatree.loop.scanners.board_reconcile.pr_open_state", return_value="merged"):
            reconcile_board(overlay="t3-teatree", dry_run=True)
        row.refresh_from_db()
        assert row.state == PullRequest.State.OPEN
        assert not ScanCursor.objects.exists()

    def test_expired_deadline_does_not_read_or_advance_the_cursor(self) -> None:
        row = _row(1)
        with (
            patch("teatree.loop.scanners.board_reconcile.pr_open_state") as read,
            scanner_deadline(time.monotonic() - 1),
        ):
            BoardReconcileScanner(overlay_name="t3-teatree").scan()
        row.refresh_from_db()
        assert row.state == PullRequest.State.OPEN
        read.assert_not_called()
        assert not ScanCursor.objects.exists()

    def test_rule_u_reuses_the_one_budgeted_pr_read(self) -> None:
        row = _row(1, state="merged")
        calls = []
        with patch(
            "teatree.loop.scanners.board_reconcile.pr_open_state",
            side_effect=lambda url: calls.append(url) or PrOpenState.OPEN,
        ):
            report = reconcile_board(overlay="t3-teatree", probe_budget=1)
        assert calls == [row.url]
        assert report.probes == 1
        row.ticket.refresh_from_db()
        assert row.ticket.state == "pr_opened"

    def _assert_rule_u_keeps_an_unconfirmed_ticket(self, answer: str | Exception) -> None:
        row = _row(1, state=Ticket.State.MERGED)
        with patch("teatree.loop.scanners.board_reconcile.pr_open_state", side_effect=[answer]) as read:
            report = reconcile_board(overlay="t3-teatree", probe_budget=1)

        read.assert_called_once_with(row.url)
        assert report.probes == 1
        assert report.facts["unknown"] == 1
        assert not any(transition.action == BoardAction.REOPENED_UNMERGED for transition in report.transitions)
        row.refresh_from_db()
        assert row.state == PullRequest.State.OPEN
        assert row.ticket.state == Ticket.State.MERGED

    def test_rule_u_does_not_reopen_on_an_unknown_forge_read(self) -> None:
        self._assert_rule_u_keeps_an_unconfirmed_ticket(PrOpenState.UNKNOWN)

    def test_rule_u_does_not_reopen_on_a_blank_forge_read(self) -> None:
        self._assert_rule_u_keeps_an_unconfirmed_ticket("")

    def test_rule_u_does_not_reopen_on_a_failed_forge_read(self) -> None:
        self._assert_rule_u_keeps_an_unconfirmed_ticket(OSError("forge unavailable"))

    def test_rule_u_does_not_read_or_reopen_after_the_scan_deadline(self) -> None:
        row = _row(1, state="merged")
        with (
            patch("teatree.loop.scanners.board_reconcile.pr_open_state", return_value="open") as read,
            scanner_deadline(time.monotonic() - 1),
        ):
            report = reconcile_board(overlay="t3-teatree", probe_budget=1)
        read.assert_not_called()
        assert report.probes == 0
        row.ticket.refresh_from_db()
        assert row.ticket.state == "merged"
