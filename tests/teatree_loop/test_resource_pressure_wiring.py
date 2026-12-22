"""Wiring tests for the resource-pressure scanner.

Covers the dispatch routing (``resource.*`` → the right action kind/zone)
and the ``build_default_jobs`` global registration.
"""

from unittest.mock import patch

from django.test import TestCase

from teatree.loop.dispatch import dispatch
from teatree.loop.scanners.base import ScanSignal


class DispatchRoutingTests(TestCase):
    """``resource.*`` signals route to the mechanical handler or the statusline."""

    def test_cleanup_needed_routes_to_free_resources_mechanical(self) -> None:
        signal = ScanSignal(kind="resource.cleanup_needed", summary="disk crit", payload={"resource": "disk"})
        actions = dispatch([signal])
        assert len(actions) == 1
        assert actions[0].kind == "mechanical"
        assert actions[0].zone == "free_resources"

    def test_pressure_warn_routes_to_action_needed_statusline_only(self) -> None:
        signal = ScanSignal(kind="resource.pressure_warn", summary="disk warn", payload={"resource": "disk"})
        actions = dispatch([signal])
        assert len(actions) == 1
        assert actions[0].kind == "statusline"
        assert actions[0].zone == "action_needed"

    def test_cleanup_failed_routes_to_action_needed_statusline(self) -> None:
        signal = ScanSignal(kind="resource.cleanup_failed", summary="purge failed", payload={})
        actions = dispatch([signal])
        assert len(actions) == 1
        assert actions[0].kind == "statusline"
        assert actions[0].zone == "action_needed"

    def test_probe_inert_routes_to_action_needed_statusline(self) -> None:
        """An inert probe is an operator problem: it means the ladder is not protecting the box."""
        signal = ScanSignal(kind="resource.probe_inert", summary="ram probe inert", payload={"resource": "ram"})
        actions = dispatch([signal])
        assert len(actions) == 1
        assert actions[0].kind == "statusline"
        assert actions[0].zone == "action_needed", "an unprotected box must not render as routine in_flight noise"


class BuilderTests(TestCase):
    def test_build_default_jobs_wires_global_scanner(self) -> None:
        from teatree.loop.global_scanner_factories import build_default_jobs
        from teatree.loop.scanners.resource_pressure import ResourcePressureScanner

        fake = ResourcePressureScanner()
        with patch("teatree.loop.global_scanner_factories._resource_pressure_scanner", return_value=fake):
            jobs = build_default_jobs()
        assert any(j.scanner is fake and j.overlay == "" for j in jobs)
