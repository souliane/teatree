"""A subscription account the overlay routes over counts as healthy only on a fresh healthy reading."""

import os
from collections.abc import Generator
from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from django.core.cache import cache
from django.utils import timezone

from teatree.core.models import ConfigSetting
from teatree.core.models.anthropic_token_usage import AnthropicTokenUsage
from teatree.credential_config import TokenKind
from teatree.incidents.stale_exhaustion_window import subscription_account_reads_healthy
from teatree.llm.rate_limits import RateLimitSnapshot
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.token_rows import RowIdentity, TokenSource, TokenStatus, blank_row

pytestmark = pytest.mark.django_db

OAUTH_PATHS = "anthropic_oauth_pass_paths"
UNREAD_ACCOUNT = "anthropic/unread-account"


@pytest.fixture(autouse=True)
def _no_remembered_readings() -> Generator[None]:
    cache.clear()
    yield
    cache.clear()


def _reading(pass_path: str, *, spent: bool) -> None:
    now = timezone.now()
    AnthropicTokenUsage.objects.create(
        pass_path=pass_path,
        utilization_5h=1.0 if spent else 0.1,
        utilization_7d=1.0 if spent else 0.1,
        status_5h="rejected" if spent else "allowed",
        status_7d="rejected" if spent else "allowed",
        checked_at=now,
        valid_until=now + timedelta(minutes=5),
    )


def _account(pass_path: str, *, setting: str = OAUTH_PATHS, spent: bool, scope: str = "") -> None:
    ConfigSetting.objects.set_value(setting, [pass_path], scope=scope)
    _reading(pass_path, spent=spent)


def _probed(status: TokenStatus) -> tuple[object, bool]:
    return blank_row(RowIdentity(UNREAD_ACCOUNT, TokenKind.OAUTH, TokenSource.STORE), status), True


class TestStaleExhaustionWindow:
    def test_an_account_reading_healthy_counts(self) -> None:
        _account("anthropic/new-account", spent=False)

        assert subscription_account_reads_healthy(FACTORY_OVERLAY)

    def test_accounts_reading_spent_do_not(self) -> None:
        _account("anthropic/spent-account", spent=True)

        assert not subscription_account_reads_healthy(FACTORY_OVERLAY)

    def test_a_funded_api_key_does_not_count(self) -> None:
        _account("anthropic/api-key", setting="anthropic_api_key_pass_paths", spent=False)

        assert not subscription_account_reads_healthy(FACTORY_OVERLAY)

    def test_the_overlay_list_replaces_the_global_one_as_routing_does(self) -> None:
        _account("anthropic/global-healthy", spent=False)
        _account("anthropic/factory-spent", spent=True, scope=FACTORY_OVERLAY)

        assert not subscription_account_reads_healthy(FACTORY_OVERLAY)

    def test_an_account_with_no_fresh_reading_is_probed(self) -> None:
        ConfigSetting.objects.set_value(OAUTH_PATHS, [UNREAD_ACCOUNT])

        with patch(
            "teatree.incidents.stale_exhaustion_window.TokenReport.reserve_row",
            return_value=_probed(TokenStatus.HEALTHY),
        ) as reserve_row:
            assert subscription_account_reads_healthy(FACTORY_OVERLAY)

        reserve_row.assert_called_once_with(UNREAD_ACCOUNT)

    def test_an_unreachable_account_is_not_probed_again_within_the_wait(self) -> None:
        ConfigSetting.objects.set_value(OAUTH_PATHS, [UNREAD_ACCOUNT])

        with patch(
            "teatree.incidents.stale_exhaustion_window.TokenReport.reserve_row",
            return_value=_probed(TokenStatus.UNREACHABLE),
        ) as reserve_row:
            assert not subscription_account_reads_healthy(FACTORY_OVERLAY)
            assert not subscription_account_reads_healthy(FACTORY_OVERLAY)

        reserve_row.assert_called_once()

    def test_the_environment_account_counts_and_is_read_from_the_environment(self) -> None:
        _account("anthropic/spent-account", spent=True)
        reader = Mock(return_value=_healthy_snapshot())

        with (
            patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "TOK-env"}),
            patch("teatree.token_report.read_rate_limits", reader),
            patch("teatree.credential_config.read_pass", return_value=""),
        ):
            assert subscription_account_reads_healthy(FACTORY_OVERLAY)

        reader.assert_called_once_with("TOK-env", is_oauth=True)


def _healthy_snapshot() -> RateLimitSnapshot:
    reset = timezone.now() + timedelta(hours=3)
    return RateLimitSnapshot(
        organization_id="org-env",
        unified_5h_status="allowed",
        unified_5h_utilization=0.1,
        unified_5h_reset=reset,
        unified_7d_status="allowed",
        unified_7d_utilization=0.1,
        unified_7d_reset=reset,
        retry_after=None,
    )
