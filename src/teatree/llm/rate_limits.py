r"""Read an Anthropic token's rate-limit health (``teatree.llm.rate_limits``).

FOUNDATION-pure: HTTP + header parsing only — no DB, no domain import. One
tiny ``POST /v1/messages`` (``claude-sonnet-5-5``, ``max_tokens=1``) is signed with the
token and its response is folded into a frozen result.

Two credential shapes are probed differently, because Anthropic reports their headroom
differently:

*   A **subscription OAuth** token (``authorization: Bearer`` + ``anthropic-beta:
    oauth-2025-04-20`` + the Claude Code system prompt) emits the
    ``anthropic-ratelimit-unified-{5h,7d}-*`` headers. :func:`read_rate_limits` folds them
    into a :class:`RateLimitSnapshot`; a **429 still carries these headers**, so a 200 and
    a 429 are treated ALIKE.
*   A **metered API key** (``x-api-key`` — NO ``Bearer``, NO oauth beta) does NOT emit
    the unified windows. A funded key returns 200 with the standard per-minute
    ``anthropic-ratelimit-{requests,tokens}-*`` headers; an out-of-credits key returns a
    400 whose body says the credit balance is too low. :func:`read_api_key_status` folds
    those into a :class:`MeteredKeySnapshot` (funded vs out-of-credits + per-minute
    headroom) — the exact prepaid dollar balance is NOT available to a standard key.

For both, a network error or an unexpected status is a failure
(:class:`RateLimitProbeError`), and so is a :func:`read_rate_limits` answer carrying no
unified header at all. The token is used ONLY to sign the request header — it is
never logged and never stored on the returned result. The HTTP call is injected
(:class:`Transport`) so tests drive canned ``(status, headers, body)`` triples with no
real network; the default transport uses ``httpx``.

The header names follow Anthropic's response-header conventions and are centralised as
module constants so a naming drift is a one-line fix. ``utilization`` is a 0.0-1.0
fraction — ``None`` when the header is absent, because an unreported window is UNKNOWN
and rendering it as ``0 %`` reads as measured headroom; ``*-reset`` is Unix epoch seconds
parsed to a tz-aware UTC ``datetime``; ``retry-after`` is whole seconds. The one exception
is an answer giving the week and no ``5h`` header at all: that login has no five-hour
limit, so its five-hour window reads unused under :data:`NO_LIMIT_STATUS`.

Beyond the two windows the same response carries the account-wide
``anthropic-ratelimit-unified-status`` plus ``-representative-claim``, which names WHICH
window that verdict speaks for, and the ``-overage-*`` set describing the extra-usage
balance (:class:`OverageUsage`).
"""

import datetime as dt
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol

import httpx

from teatree.llm.credentials import ANTHROPIC_BASE_URL_ENV

API_ROOT = "https://api.anthropic.com"
_MESSAGES = "/v1/messages"
#: What signs a probe of a metered key.
_KEY_HEADER = "x-api-key"
_PROBE_MODEL = "claude-sonnet-5-5"
_ANTHROPIC_VERSION = "2023-06-01"
_OAUTH_BETA = "oauth-2025-04-20"
_CLAUDE_CODE_SYSTEM_PROMPT = "You are Claude Code, Anthropic's official CLI for Claude."
_PROBE_TIMEOUT_SECONDS = 20.0

# The two response statuses that carry rate-limit headers: a healthy 200 and a
# throttled 429 both report the account's current unified windows.
_OK = 200
_RATE_LIMITED = 429

# A metered API key that is out of credits answers the probe with a 400 whose body
# names the credit balance — matched on the message text, NOT the bare status (other
# 400s exist), so only a genuine credit-balance error becomes OUT_OF_CREDITS.
_CREDIT_ERROR_STATUS = 400
_CREDIT_BALANCE_MARKER = "credit balance"
_KEY_REFUSED_STATUSES = frozenset({401, 403})

# Unified rate-limit response headers (lower-cased; the reader lower-cases every
# incoming header key so a case-variant or an httpx.Headers both resolve).
_ORG_ID = "anthropic-organization-id"
_RETRY_AFTER = "retry-after"
_UNIFIED_STATUS = "anthropic-ratelimit-unified-status"
_REPRESENTATIVE_CLAIM = "anthropic-ratelimit-unified-representative-claim"
_5H_STATUS = "anthropic-ratelimit-unified-5h-status"
_5H_UTILIZATION = "anthropic-ratelimit-unified-5h-utilization"
_5H_RESET = "anthropic-ratelimit-unified-5h-reset"
_7D_STATUS = "anthropic-ratelimit-unified-7d-status"
_7D_UTILIZATION = "anthropic-ratelimit-unified-7d-utilization"
_7D_RESET = "anthropic-ratelimit-unified-7d-reset"
_5H_SURPASSED = "anthropic-ratelimit-unified-5h-surpassed-threshold"
_7D_SURPASSED = "anthropic-ratelimit-unified-7d-surpassed-threshold"
_FALLBACK = "anthropic-ratelimit-unified-fallback"
_UNIFIED_PREFIX = "anthropic-ratelimit-unified-"
_5H_PREFIX = f"{_UNIFIED_PREFIX}5h-"
#: The five-hour status teatree records for a login that has no five-hour limit.
NO_LIMIT_STATUS = "no_limit"

# Extra-usage (overage) headers — the same probe response carries them.
_OVERAGE_STATUS = "anthropic-ratelimit-unified-overage-status"
_OVERAGE_UTILIZATION = "anthropic-ratelimit-unified-overage-utilization"
_OVERAGE_RESET = "anthropic-ratelimit-unified-overage-reset"
_OVERAGE_IN_USE = "anthropic-ratelimit-unified-overage-in-use"
_OVERAGE_DISABLED_REASON = "anthropic-ratelimit-unified-overage-disabled-reason"

# Metered API-key per-minute headers (a funded key emits these on the 200 probe).
_REQUESTS_REMAINING = "anthropic-ratelimit-requests-remaining"
_REQUESTS_LIMIT = "anthropic-ratelimit-requests-limit"
_TOKENS_REMAINING = "anthropic-ratelimit-tokens-remaining"
_INPUT_TOKENS_REMAINING = "anthropic-ratelimit-input-tokens-remaining"
_OUTPUT_TOKENS_REMAINING = "anthropic-ratelimit-output-tokens-remaining"


class RateLimitProbeError(RuntimeError):
    """The probe could not read the account's rate-limit headers.

    Raised for a transport/network failure, a non-{200,429} error status, or a 200/429
    carrying no unified header — the signals that carry NO usable rate-limit headers. A
    429 that carries them is NOT an error here: it yields a normal snapshot.
    """


class ApiKeyRefusedError(RateLimitProbeError):
    """The provider refused the metered key itself (401 or 403): a rejected key, not an unreachable probe."""


@dataclass(frozen=True)
class ProbeResponse:
    """The status code, response headers, and body text of one rate-limit probe.

    *body* is the raw response text — read only on the metered path to detect the
    out-of-credits ``400`` (the OAuth path never needs it), so it defaults to ``""``.
    """

    status_code: int
    headers: Mapping[str, str]
    body: str = ""


#: The injected HTTP seam. Given the request headers + JSON body, perform the
#: ``POST /v1/messages`` and return its status + response headers. The default is
#: :func:`_httpx_transport`; tests pass a fake returning canned pairs.
type Transport = Callable[[Mapping[str, str], Mapping[str, object]], ProbeResponse]


@dataclass(frozen=True)
class OverageUsage:
    """The account's extra-usage (overage) balance, parsed from the ``-overage-*`` headers.

    ``disabled_reason`` names why extra usage cannot absorb work (``org_level_disabled`` /
    ``out_of_credits`` / ``org_spend_cap_reached``) and is ``""`` while it can.
    """

    status: str = ""
    utilization: float | None = None
    reset: dt.datetime | None = None
    in_use: bool = False
    disabled_reason: str = ""

    @property
    def is_available(self) -> bool:
        return not self.disabled_reason


@dataclass(frozen=True)
class RateLimitSnapshot:
    """One account's unified rate-limit health, parsed from the response headers.

    Deliberately token-free: the credential value that signed the probe is never
    carried here. ``*_status`` is the raw status word (e.g. ``allowed`` /
    ``rejected``); ``*_utilization`` is a 0.0-1.0 fraction, ``None`` when the header is
    absent/unparsable (unknown, NOT idle); ``*_reset`` is a tz-aware UTC datetime
    (``None`` when the header is absent/unparsable); ``retry_after`` is whole seconds
    (``None`` when absent). :attr:`representative_claim` names which window
    :attr:`unified_status` speaks for — ``five_hour`` or ``seven_day``.
    """

    organization_id: str
    unified_5h_status: str
    unified_5h_utilization: float | None
    unified_5h_reset: dt.datetime | None
    unified_7d_status: str
    unified_7d_utilization: float | None
    unified_7d_reset: dt.datetime | None
    retry_after: int | None
    unified_status: str = ""
    representative_claim: str = ""
    #: The warning thresholds the API itself applies to each window, when it reports them —
    #: authoritative where teatree's shipped bands are only a guess at the same line.
    warn_above_5h: float | None = None
    warn_above_7d: float | None = None
    fallback: str = ""
    overage: OverageUsage = field(default_factory=OverageUsage)

    @classmethod
    def from_headers(cls, headers: Mapping[str, str]) -> "RateLimitSnapshot":
        """Fold a case-insensitive header map into the snapshot (missing → defaults)."""
        lower = _lower_headers(headers)
        week = _parse_optional_fraction(lower.get(_7D_UTILIZATION))
        # A present but unreadable five-hour header is not a missing one: it stays unknown.
        unlimited = week is not None and not any(name.startswith(_5H_PREFIX) for name in lower)
        return cls(
            organization_id=lower.get(_ORG_ID, ""),
            unified_5h_status=NO_LIMIT_STATUS if unlimited else lower.get(_5H_STATUS, ""),
            unified_5h_utilization=0.0 if unlimited else _parse_optional_fraction(lower.get(_5H_UTILIZATION)),
            unified_5h_reset=_parse_reset(lower.get(_5H_RESET)),
            unified_7d_status=lower.get(_7D_STATUS, ""),
            unified_7d_utilization=week,
            unified_7d_reset=_parse_reset(lower.get(_7D_RESET)),
            retry_after=_parse_int(lower.get(_RETRY_AFTER)),
            unified_status=lower.get(_UNIFIED_STATUS, ""),
            representative_claim=lower.get(_REPRESENTATIVE_CLAIM, ""),
            warn_above_5h=_parse_optional_fraction(lower.get(_5H_SURPASSED)),
            warn_above_7d=_parse_optional_fraction(lower.get(_7D_SURPASSED)),
            fallback=lower.get(_FALLBACK, ""),
            overage=_overage_from(lower),
        )


@dataclass(frozen=True)
class MeteredKeySnapshot:
    """A metered API key's credit state + per-minute rate-limit headroom.

    A metered key does NOT emit the unified ``*-5h`` / ``*-7d`` windows an OAuth
    subscription does. A funded key (HTTP 200) reports the standard per-minute
    ``anthropic-ratelimit-{requests,tokens}-*`` headers; an out-of-credits key is
    signalled by the 400 "credit balance is too low" body. The exact prepaid dollar
    balance is not exposed to a standard key, so :attr:`out_of_credits` (funded vs
    depleted) is the coarsest feasible credit signal. Token-free, like
    :class:`RateLimitSnapshot`: an ``int | None`` field is ``None`` when its header is
    absent.
    """

    organization_id: str
    out_of_credits: bool
    requests_remaining: int | None
    requests_limit: int | None
    tokens_remaining: int | None
    input_tokens_remaining: int | None
    output_tokens_remaining: int | None

    @classmethod
    def funded(cls, headers: Mapping[str, str]) -> "MeteredKeySnapshot":
        """A funded key's per-minute headroom, parsed from the 200 response headers."""
        lower = _lower_headers(headers)
        return cls(
            organization_id=lower.get(_ORG_ID, ""),
            out_of_credits=False,
            requests_remaining=_parse_int(lower.get(_REQUESTS_REMAINING)),
            requests_limit=_parse_int(lower.get(_REQUESTS_LIMIT)),
            tokens_remaining=_parse_int(lower.get(_TOKENS_REMAINING)),
            input_tokens_remaining=_parse_int(lower.get(_INPUT_TOKENS_REMAINING)),
            output_tokens_remaining=_parse_int(lower.get(_OUTPUT_TOKENS_REMAINING)),
        )

    @classmethod
    def depleted(cls, headers: Mapping[str, str]) -> "MeteredKeySnapshot":
        """An out-of-credits key: only the org id survives; no per-minute headroom."""
        return cls(
            organization_id=_lower_headers(headers).get(_ORG_ID, ""),
            out_of_credits=True,
            requests_remaining=None,
            requests_limit=None,
            tokens_remaining=None,
            input_tokens_remaining=None,
            output_tokens_remaining=None,
        )


class RateLimitReader(Protocol):
    """The reader seam a routing selector injects — :func:`read_rate_limits` satisfies it.

    Selectors depend on this narrow ``(token, *, is_oauth) -> RateLimitSnapshot``
    surface so a test can map a token to a canned snapshot without the HTTP layer,
    while production passes the real :func:`read_rate_limits`.
    """

    def __call__(self, token: str, *, is_oauth: bool) -> RateLimitSnapshot: ...


#: The metered-key reader seam a routing selector / reporter injects —
#: :func:`read_api_key_status` satisfies it. A metered key has no ``is_oauth`` axis
#: (it is always ``x-api-key``), so the seam is a plain ``(token) -> MeteredKeySnapshot``.
type MeteredKeyReader = Callable[[str], MeteredKeySnapshot]


def read_rate_limits(
    token: str,
    *,
    is_oauth: bool,
    transport: Transport | None = None,
) -> RateLimitSnapshot:
    """Probe *token*'s account once and return its :class:`RateLimitSnapshot`.

    *is_oauth* adds the ``anthropic-beta: oauth-2025-04-20`` header and the Claude Code
    system prompt the subscription OAuth token needs (a metered API key omits both). A 200
    or a 429 both parse to a snapshot; any other status, an answer with no unified header,
    or a transport error raises :class:`RateLimitProbeError`. The token signs the request
    and is never logged.
    """
    call = transport or _httpx_transport
    body = {**_PROBE_BODY, "system": _CLAUDE_CODE_SYSTEM_PROMPT} if is_oauth else _PROBE_BODY
    try:
        response = call(request_headers(token, is_oauth=is_oauth), body)
    except httpx.HTTPError as exc:
        msg = f"rate-limit probe transport failed: {type(exc).__name__}"
        raise RateLimitProbeError(msg) from exc
    if response.status_code not in {_OK, _RATE_LIMITED}:
        msg = f"rate-limit probe returned status {response.status_code}"
        raise RateLimitProbeError(msg)
    if not any(name.lower().startswith(_UNIFIED_PREFIX) for name in response.headers):
        msg = f"rate-limit probe returned status {response.status_code} with no anthropic-ratelimit-unified-* header"
        raise RateLimitProbeError(msg)
    return RateLimitSnapshot.from_headers(response.headers)


def read_api_key_status(token: str, *, transport: Transport | None = None) -> MeteredKeySnapshot:
    """Probe a metered API *key* once and return its :class:`MeteredKeySnapshot`.

    A metered key authenticates with ``x-api-key`` (no ``Bearer``, no oauth beta) and
    does NOT emit the unified windows: a funded key returns 200 with the per-minute
    headers, an out-of-credits key returns a 400 whose body says the credit balance is
    too low (matched on the message, not the bare status), and a refused key (401/403)
    raises :class:`ApiKeyRefusedError`. Any other status — or a transport error — raises
    :class:`RateLimitProbeError`. The key signs the request and
    is never logged.
    """
    call = transport or _httpx_transport
    try:
        response = call(api_key_headers(token), _PROBE_BODY)
    except httpx.HTTPError as exc:
        msg = f"api-key probe transport failed: {type(exc).__name__}"
        raise RateLimitProbeError(msg) from exc
    if response.status_code == _OK:
        return MeteredKeySnapshot.funded(response.headers)
    if response.status_code == _CREDIT_ERROR_STATUS and _is_credit_balance_error(response.body):
        return MeteredKeySnapshot.depleted(response.headers)
    msg = f"api-key probe returned status {response.status_code}"
    if response.status_code in _KEY_REFUSED_STATUSES:
        raise ApiKeyRefusedError(msg)
    raise RateLimitProbeError(msg)


_PROBE_BODY: Mapping[str, object] = {
    "model": _PROBE_MODEL,
    "max_tokens": 1,
    "messages": [{"role": "user", "content": "."}],
}


def request_headers(token: str, *, is_oauth: bool) -> dict[str, str]:
    headers = {
        "authorization": f"Bearer {token}",
        "anthropic-version": _ANTHROPIC_VERSION,
        "content-type": "application/json",
    }
    if is_oauth:
        headers["anthropic-beta"] = _OAUTH_BETA
    return headers


def api_key_headers(token: str) -> dict[str, str]:
    return {
        _KEY_HEADER: token,
        "anthropic-version": _ANTHROPIC_VERSION,
        "content-type": "application/json",
    }


def _is_credit_balance_error(body: str) -> bool:
    """Whether a probe body is the metered "credit balance is too low" 400 error."""
    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        return False
    error = payload.get("error") if isinstance(payload, dict) else None
    message = error.get("message", "") if isinstance(error, dict) else ""
    return _CREDIT_BALANCE_MARKER in str(message).lower()


def _httpx_transport(headers: Mapping[str, str], body: Mapping[str, object]) -> ProbeResponse:
    """A metered key is asked about where the runs it pays for go; a subscription login serves Anthropic alone."""
    redirected = os.environ.get(ANTHROPIC_BASE_URL_ENV, "").strip().rstrip("/") if _KEY_HEADER in headers else ""
    url = f"{redirected or API_ROOT}{_MESSAGES}"
    response = httpx.post(url, headers=dict(headers), json=dict(body), timeout=_PROBE_TIMEOUT_SECONDS)
    return ProbeResponse(status_code=response.status_code, headers=response.headers, body=response.text)


def _lower_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {key.lower(): value for key, value in headers.items()}


def used_fraction(utilization: float | None) -> float:
    """A window's used fraction for arithmetic — an unreported window reads as fully free."""
    return 0.0 if utilization is None else utilization


def _overage_from(lower: Mapping[str, str]) -> OverageUsage:
    return OverageUsage(
        status=lower.get(_OVERAGE_STATUS, ""),
        utilization=_parse_optional_fraction(lower.get(_OVERAGE_UTILIZATION)),
        reset=_parse_reset(lower.get(_OVERAGE_RESET)),
        in_use=_parse_bool(lower.get(_OVERAGE_IN_USE)),
        disabled_reason=lower.get(_OVERAGE_DISABLED_REASON, ""),
    )


def _parse_optional_fraction(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _parse_bool(raw: str | None) -> bool:
    return (raw or "").strip().lower() == "true"


def _parse_int(raw: str | None) -> int | None:
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _parse_reset(raw: str | None) -> dt.datetime | None:
    """Fold a unified-window ``*-reset`` header into a tz-aware UTC ``datetime``.

    Anthropic emits the reset instant as Unix epoch **seconds** (e.g. ``"1784476200"``),
    NOT an RFC 3339 timestamp; ``None`` when the header is absent or not an integer.
    """
    if not raw:
        return None
    try:
        epoch_seconds = int(raw)
    except ValueError:
        return None
    return dt.datetime.fromtimestamp(epoch_seconds, tz=dt.UTC)
