"""The factory signals report read tool returns the registered signal set over the requested window."""

from django.test import TestCase

from teatree.core.factory.factory_signals import SIGNALS, VISIBILITY_SIGNALS
from teatree.mcp import factory_reports


class TestFactorySignals(TestCase):
    def test_returns_the_registered_signal_report_shape(self) -> None:
        report = factory_reports.factory_signals()

        assert report["window_days"] == 28
        assert report["verdict"] in {"ok", "regressing", "red"}
        assert {row["provider_id"] for row in report["signals"]} == {
            spec.provider_id for spec in (*SIGNALS, *VISIBILITY_SIGNALS)
        }

    def test_window_days_flows_through(self) -> None:
        assert factory_reports.factory_signals(window_days=14)["window_days"] == 14
