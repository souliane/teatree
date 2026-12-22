import os
import subprocess
import sys
import time
from unittest.mock import patch

import httpx
import pytest
import sentry_sdk
from django.db import transaction
from django.test import TestCase, TransactionTestCase

from teatree.box_probe import write_window_guard
from teatree.utils.throttled_log import reset_throttle


class TestWriteWindowGuard(TransactionTestCase):
    def test_each_io_transport_is_refused_inside_a_write_window(self) -> None:
        with patch.dict(os.environ, FACTORY_WRITE_GUARD="raise"), transaction.atomic():
            with pytest.raises(write_window_guard.WriteWindowIOError):
                time.sleep(0)
            with pytest.raises(write_window_guard.WriteWindowIOError):
                subprocess.run([sys.executable, "-c", "pass"], check=True, timeout=5)
            with (
                httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client,
                pytest.raises(write_window_guard.WriteWindowIOError),
            ):
                client.get("https://example.invalid")

    def test_warn_mode_logs_once_per_call_site_and_off_is_silent(self) -> None:
        with (
            patch.dict(os.environ, FACTORY_WRITE_GUARD="warn"),
            transaction.atomic(),
            self.assertLogs(write_window_guard.logger, "WARNING") as logged,
        ):
            for _ in range(2):
                time.sleep(0)
        assert len(logged.output) == 1
        assert "I/O inside write window" in logged.output[0]
        assert "test_warn_mode" in logged.output[0]
        with patch.dict(os.environ, FACTORY_WRITE_GUARD="off"), transaction.atomic():
            time.sleep(0)

    def test_outside_a_transaction_is_silent(self) -> None:
        with patch.dict(os.environ, FACTORY_WRITE_GUARD="raise"):
            time.sleep(0)

    def test_http_warnings_distinguish_application_call_sites(self) -> None:
        reset_throttle()
        with (
            patch.dict(os.environ, FACTORY_WRITE_GUARD="warn"),
            transaction.atomic(),
            httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client,
            self.assertLogs(write_window_guard.logger, "WARNING") as logged,
        ):
            for _ in range(2):
                client.get("https://example.invalid/first")
            client.get("https://example.invalid/second")
        assert len(logged.output) == 2

    def test_http_call_sites_stay_distinct_once_sentry_has_wrapped_the_client(self) -> None:
        sentry_sdk.Client(dsn="https://public@example.invalid/1").close()
        self.test_http_warnings_distinguish_application_call_sites()

    def test_subprocess_warnings_distinguish_application_call_sites(self) -> None:
        reset_throttle()
        with (
            patch.dict(os.environ, FACTORY_WRITE_GUARD="warn"),
            transaction.atomic(),
            self.assertLogs(write_window_guard.logger, "WARNING") as logged,
        ):
            for _ in range(2):
                subprocess.run([sys.executable, "-c", "pass"], check=True, timeout=5)
            subprocess.run([sys.executable, "-c", "pass"], check=True, timeout=5)
        warnings = [
            record
            for record in logged.records
            if record.getMessage().startswith("I/O inside write window: subprocess\n")
        ]
        assert len(warnings) == 2


class TestFrameworkAtomics(TestCase):
    def test_testcase_scaffolding_is_not_a_write_window(self) -> None:
        with patch.dict(os.environ, FACTORY_WRITE_GUARD="raise"):
            time.sleep(0)
            with transaction.atomic(), pytest.raises(write_window_guard.WriteWindowIOError):
                time.sleep(0)
