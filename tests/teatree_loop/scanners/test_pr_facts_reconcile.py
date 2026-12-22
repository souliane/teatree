"""Recorded PR facts converge through the existing board job without intake or model work."""

import time
from collections.abc import Callable
from unittest.mock import patch

from django.db import connection
from django.test import TransactionTestCase

from teatree.core.backend_factory import OverlayBackends
from teatree.core.models import Loop, MergeVoid, Mode, ModeOverride, PullRequest, ScanCursor, Task, Ticket
from teatree.loop.scanners.board_reconcile import reconcile_board
from teatree.loop.scanners.board_reconcile_report import BoardReconcileReport
from teatree.loop.scanners.scan_deadline import scanner_deadline
from teatree.loops.housekeeping.loop import MINI_LOOP


def _row(iid: int, state: str = "pr_opened", *, pr_state: str = PullRequest.State.OPEN) -> PullRequest:
    ticket = Ticket.objects.create(
        overlay="t3-teatree",
        state=state,
        issue_url=f"https://gitlab.com/example-org/example-repo/-/work_items/{iid}",
        extra={"test_provenance": "keep this unrelated ticket state"},
    )
    return PullRequest.objects.create(
        ticket=ticket,
        overlay="t3-teatree",
        repo="example-org/example-repo",
        iid=str(iid),
        url=f"https://gitlab.com/example-org/example-repo/-/merge_requests/{iid}",
        state=pr_state,
    )


def _scan(read: Callable[[str], str]) -> BoardReconcileReport:
    with patch("teatree.loop.scanners.board_reconcile.pr_open_state", read):
        return reconcile_board(overlay="t3-teatree", facts_only=True)


class TestPeriodicPrFacts(TransactionTestCase):
    def test_recorded_rows_are_covered_without_intake_or_ticket_state_filters(self) -> None:
        rows = [_row(1, "pr_opened"), _row(2, "ignored"), _row(3, "work_started")]
        before = list(Ticket.objects.order_by("pk").values("id", "state", "extra"))
        counts = (Task.objects.count(), MergeVoid.objects.count())
        states = {rows[0].url: "merged", rows[1].url: "closed", rows[2].url: "unknown"}
        transactions = []

        def read(url: str) -> str:
            transactions.append(connection.in_atomic_block)
            return states[url]

        report = _scan(read)
        assert list(PullRequest.objects.order_by("pk").values_list("state", flat=True)) == [
            PullRequest.State.MERGED,
            PullRequest.State.CLOSED,
            PullRequest.State.OPEN,
        ]
        assert transactions == [False, False, False]
        assert list(Ticket.objects.order_by("pk").values("id", "state", "extra")) == before
        assert (Task.objects.count(), MergeVoid.objects.count()) == counts
        assert report.facts["attempted"] == 3
        assert report.facts["settled"] == 2
        assert report.facts["unknown"] == 1
        again = _scan(read)
        assert again.facts["settled"] == 0
        assert again.facts["attempted"] == 1

    def test_a_fresh_scanner_does_not_starve_later_rows_behind_unknown_facts(self) -> None:
        rows = [_row(iid) for iid in range(1, 34)]
        calls = []

        def read(url: str) -> str:
            calls.append(url)
            return "merged" if url == rows[-1].url else "unknown"

        first = _scan(read)
        assert 0 < first.facts["attempted"] <= 32
        rows[-1].refresh_from_db()
        assert rows[-1].state == PullRequest.State.OPEN
        assert ScanCursor.objects.filter(scope="board_reconcile:pr_facts:t3-teatree").exists()
        second = _scan(read)
        rows[-1].refresh_from_db()
        assert rows[-1].state == PullRequest.State.MERGED
        assert set(calls) == {row.url for row in rows}
        assert first.facts["attempted"] + second.facts["attempted"] <= 64

    def test_an_expired_scan_deadline_neither_reads_nor_claims_an_attempt(self) -> None:
        row = _row(1)
        calls = []
        with scanner_deadline(time.monotonic() - 1):
            report = _scan(lambda url: calls.append(url) or "merged")
        row.refresh_from_db()
        assert not calls
        assert row.state == PullRequest.State.OPEN
        assert not ScanCursor.objects.exists()
        assert report.facts["attempted"] == 0
        assert report.facts["not_started"] == 1

    def test_reader_errors_rotate_without_becoming_a_terminal_fact(self) -> None:
        row = _row(1)

        def unreadable(_url: str) -> str:
            message = "the fixture forge cannot be read"
            raise OSError(message)

        report = _scan(unreadable)
        row.refresh_from_db()
        assert row.state == PullRequest.State.OPEN
        assert ScanCursor.objects.filter(scope="board_reconcile:pr_facts:t3-teatree", last_read=str(row.pk)).exists()
        assert report.facts["attempted"] == 1
        assert report.facts["unknown"] == 1
        assert report.facts["settled"] == 0
        assert report.facts["completed"] == 0

    def test_closed_and_merged_rows_keep_their_existing_terminal_contract(self) -> None:
        _row(1, pr_state=PullRequest.State.CLOSED)
        _row(2, pr_state=PullRequest.State.MERGED)
        calls = []
        report = _scan(lambda url: calls.append(url) or "merged")
        assert not calls
        assert report.facts["attempted"] == 0
        assert list(PullRequest.objects.order_by("pk").values_list("state", flat=True)) == [
            PullRequest.State.CLOSED,
            PullRequest.State.MERGED,
        ]

    def test_token_outage_keeps_fact_reconciliation_and_leaves_other_loops_off(self) -> None:
        Mode.objects.get_or_create(name="token-outage")
        ModeOverride.objects.set_override("token-outage", reason="this test exercises deterministic outage work")
        names = ("issue_implementer", "dispatch", "dream", "directive_loop")
        for name in names:
            Loop.objects.update_or_create(name=name, defaults={"enabled": False})
        before = list(Loop.objects.filter(name__in=names).order_by("name").values("id", "name", "enabled"))
        row = _row(1)
        jobs = MINI_LOOP.build_jobs(backends=[OverlayBackends(name="t3-teatree")])
        assert {job.scanner.name for job in jobs} <= {"ratchet_staleness", "board_reconcile"}
        (job,) = [job for job in jobs if job.scanner.name == "board_reconcile"]
        with patch("teatree.loop.scanners.board_reconcile.pr_open_state", return_value="merged"):
            job.scanner.scan()
        row.refresh_from_db()
        row.ticket.refresh_from_db()
        assert row.state == PullRequest.State.MERGED
        assert row.ticket.state == "pr_opened"
        assert list(Loop.objects.filter(name__in=names).order_by("name").values("id", "name", "enabled")) == before
        assert not Task.objects.exists()
