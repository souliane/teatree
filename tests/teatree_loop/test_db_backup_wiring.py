"""Wiring tests for the DB-backup scanner.

Covers the dispatch routing (``db_backup.due`` → the mechanical handler) and the
``build_default_jobs`` global registration.
"""

from unittest.mock import patch

from django.test import TestCase

from teatree.loop.dispatch import dispatch
from teatree.loop.global_scanner_factories import build_default_jobs
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.db_backup import DbBackupScanner


class DispatchRoutingTests(TestCase):
    def test_due_routes_to_run_db_backup_mechanical(self) -> None:
        signal = ScanSignal(kind="db_backup.due", summary="due", payload={})
        actions = dispatch([signal])
        assert len(actions) == 1
        assert actions[0].kind == "mechanical"
        assert actions[0].zone == "run_db_backup"


class BuilderTests(TestCase):
    def test_build_default_jobs_wires_global_scanner(self) -> None:
        fake = DbBackupScanner()
        with patch("teatree.loop.global_scanner_factories._db_backup_scanner", return_value=fake):
            jobs = build_default_jobs()
        assert any(j.scanner is fake and j.overlay == "" for j in jobs)
