"""Test fixtures for credential health readings."""

from collections.abc import Mapping

from teatree.core.models.anthropic_token_usage import REJECTED_STATUS, TokenHealthReading
from teatree.llm.rate_limits import (
    MeteredKeySnapshot,
    ProbeResponse,
    RateLimitProbeError,
    RateLimitReader,
    RateLimitSnapshot,
    read_rate_limits,
)

IDLE_FIVE_HOUR = {
    "anthropic-ratelimit-unified-5h-utilization": "0.1",
    "anthropic-ratelimit-unified-5h-status": "allowed",
}


def oauth_headers(
    week: float, *, status: str = "allowed", five_hour: Mapping[str, str] | None = None
) -> dict[str, str]:
    """A probe answer's headers: the week, and a five-hour window only when *five_hour* gives one."""
    return {
        "anthropic-ratelimit-unified-7d-utilization": str(week),
        "anthropic-ratelimit-unified-7d-status": status,
        **(five_hour or {}),
    }


def reader_over(answers: Mapping[str, Mapping[str, str]]) -> RateLimitReader:
    """The real header parser over canned response headers per token; an unlisted token is unreachable."""

    def read(token: str, *, is_oauth: bool) -> RateLimitSnapshot:
        if token not in answers:
            msg = "probe failed"
            raise RateLimitProbeError(msg)
        return read_rate_limits(token, is_oauth=is_oauth, transport=lambda _h, _b: ProbeResponse(200, answers[token]))

    return read


def reading_from_metered(snapshot: MeteredKeySnapshot) -> TokenHealthReading:
    return TokenHealthReading(
        organization_id=snapshot.organization_id,
        utilization_5h=None,
        utilization_7d=None,
        status_5h="",
        status_7d=REJECTED_STATUS if snapshot.out_of_credits else "",
        reset_5h=None,
        reset_7d=None,
    )
