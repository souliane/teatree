"""Five invented logins as one table both selectors are driven from."""

import datetime as dt
from dataclasses import dataclass

from teatree.core.models.anthropic_token_usage import TokenHealthReading
from teatree.llm.rate_limits import NO_LIMIT_STATUS, RateLimitSnapshot

AT = dt.datetime(2026, 1, 12, 12, 0, tzinfo=dt.UTC)
#: When the five-hour window of login ``A`` resets.
A_RESETS_AT = AT + dt.timedelta(hours=2)
RANKED = ("A", "B", "C", "D")


def _in(days: float) -> dt.datetime:
    return AT + dt.timedelta(days=days)


@dataclass(frozen=True)
class Login:
    name: str
    utilization_5h: float
    status_5h: str
    reset_5h: dt.datetime | None
    utilization_7d: float
    reset_7d: dt.datetime
    org: str = ""

    @property
    def organization(self) -> str:
        return self.org or f"org-{self.name.lower()}"

    @property
    def path(self) -> str:
        return f"anthropic/{self.name.lower()}/oauth"

    def reading(self) -> TokenHealthReading:
        return TokenHealthReading(
            organization_id=self.organization,
            utilization_5h=self.utilization_5h,
            utilization_7d=self.utilization_7d,
            status_5h=self.status_5h,
            status_7d="allowed",
            reset_5h=self.reset_5h,
            reset_7d=self.reset_7d,
        )

    def snapshot(self) -> RateLimitSnapshot:
        return RateLimitSnapshot(
            organization_id=self.organization,
            unified_5h_status=self.status_5h,
            unified_5h_utilization=self.utilization_5h,
            unified_5h_reset=self.reset_5h,
            unified_7d_status="allowed",
            unified_7d_utilization=self.utilization_7d,
            unified_7d_reset=self.reset_7d,
            retry_after=None,
        )


LOGINS = {
    login.name: login
    for login in (
        Login("B", 0.0, NO_LIMIT_STATUS, None, 0.80, _in(6)),
        Login("A", 0.10, "allowed", A_RESETS_AT, 0.10, _in(6.5)),
        Login("C", 0.0, NO_LIMIT_STATUS, None, 0.95, _in(4)),
        Login("D", 0.0, "allowed", AT + dt.timedelta(hours=5), 0.97, _in(3.5)),
        Login("E", 0.0, NO_LIMIT_STATUS, None, 1.0, _in(3)),
    )
}
