"""Whether a subscription account the overlay routes over reads healthy."""

from datetime import timedelta

from django.core.cache import cache

from teatree.credential_config import PassPathSelector, TokenKind
from teatree.token_report import TokenReport
from teatree.token_rows import TokenStatus

NO_READING_TTL = timedelta(minutes=5)
_NO_READING = frozenset({TokenStatus.UNREACHABLE, TokenStatus.MISSING})


def _status(report: TokenReport, account: str) -> TokenStatus:
    key = f"factory:no-health-reading:{account}"
    if (remembered := cache.get(key)) is not None:
        return TokenStatus(remembered)
    status = report.reserve_row(account)[0].status
    if status in _NO_READING:
        cache.set(key, status.value, timeout=int(NO_READING_TTL.total_seconds()))
    return status


def subscription_account_reads_healthy(scope: str) -> bool:
    report = TokenReport()
    return any(
        _status(report, account) is TokenStatus.HEALTHY for account in PassPathSelector.pool(TokenKind.OAUTH, scope)
    )
