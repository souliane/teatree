"""Shared scanner-support primitives in ``teatree.loop.scanners.base``.

``hours_since`` is the one cadence-gate helper the once-per-N-hours scanners
(``backlog_sweep``, ``provision_smoke``, ``architectural_review``,
``scanning_news``) share, replacing five copy-pasted
``(now - last_run_at).total_seconds() / 3600.0  # type: ignore[operator]`` sites.
Pure clock arithmetic — a unit test on the primitive; each scanner's DB-backed
cadence behaviour (including its never-run ``bootstrap`` branch) is pinned in its
own ``tests/teatree_loop/test_*_scanner.py``.
"""

import datetime as dt
from unittest.mock import Mock

import httpx
import pytest

from teatree.loop.scanners.base import (
    ScannerErrorClass,
    classify_failure_text,
    classify_http_error,
    hours_since,
    resolve_identities,
)


class TestHoursSince:
    def test_whole_hours_elapsed(self) -> None:
        now = dt.datetime(2026, 6, 16, 12, 0, tzinfo=dt.UTC)
        earlier = now - dt.timedelta(hours=5)
        assert hours_since(earlier, now=now) == pytest.approx(5.0)

    def test_fractional_hours_elapsed(self) -> None:
        now = dt.datetime(2026, 6, 16, 12, 0, tzinfo=dt.UTC)
        earlier = now - dt.timedelta(hours=1, minutes=30)
        assert hours_since(earlier, now=now) == pytest.approx(1.5)

    def test_zero_when_earlier_is_now(self) -> None:
        now = dt.datetime(2026, 6, 16, 12, 0, tzinfo=dt.UTC)
        assert hours_since(now, now=now) == pytest.approx(0.0)


class TestClassifyHttpError:
    @pytest.mark.parametrize("status", [502, 503])
    def test_gateway_and_availability_errors_are_network(self, status: int) -> None:
        request = httpx.Request("GET", "https://gitlab.example/api/v4/projects")
        error = httpx.HTTPStatusError("boom", request=request, response=httpx.Response(status, request=request))
        assert classify_http_error(error) == ScannerErrorClass.NETWORK


class TestResolveIdentities:
    def test_configured_aliases_are_deduplicated_in_first_seen_order(self) -> None:
        host = Mock()
        assert resolve_identities(host, ("alice", "bob", "alice")) == ("alice", "bob")

    def test_configured_aliases_win_over_the_host_user(self) -> None:
        host = Mock()
        host.current_user.return_value = "token-owner"

        assert resolve_identities(host, ("alice",)) == ("alice",)
        host.current_user.assert_not_called()

    def test_no_aliases_falls_back_to_the_host_user(self) -> None:
        host = Mock()
        host.current_user.return_value = "token-owner"
        assert resolve_identities(host, ()) == ("token-owner",)

    def test_no_aliases_and_an_empty_host_user_resolves_to_no_identity(self) -> None:
        host = Mock()
        host.current_user.return_value = ""
        assert resolve_identities(host, ()) == ()


class TestClassifyFailureText:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("API rate limit exceeded", ScannerErrorClass.RATE_LIMIT),
            ("HTTP 429 retry-after=30", ScannerErrorClass.RATE_LIMIT),
            ("HTTP 401: Unauthorized", ScannerErrorClass.AUTH),
            ("HTTP 503 Service Unavailable", ScannerErrorClass.NETWORK),
            ("dial tcp: lookup gitlab.example: no such host", ScannerErrorClass.NETWORK),
            ("HTTP 404 Not Found", ScannerErrorClass.UNKNOWN),
        ],
    )
    def test_a_failed_forge_read_is_classified_by_its_wording(self, text: str, expected: ScannerErrorClass) -> None:
        assert classify_failure_text(text) == expected
