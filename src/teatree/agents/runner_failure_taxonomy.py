"""Terminal-``ResultMessage`` failure taxonomy for the agent runner.

The pure classifiers the driver folds a non-success run through, factored out
of :mod:`teatree.agents.runner` so the driver keeps only the decision order and
this leaf owns what each terminal message MEANS: was the run stopped by a
model-access limit (:func:`limit_match`), did its context window fill
(:func:`is_context_exhaustion`), or did it end in a genuine failure that
must be recorded rather than laundered into a completion (:func:`error_result_reason`)?

Both are pure functions of the SDK message, so the taxonomy is testable without a
task, a harness, or a database — and both lanes reach the same verdict for the same
message, which is what keeps the ``claude_sdk`` and ``pydantic_ai`` failure
vocabularies from drifting apart.
"""

import re
from enum import StrEnum
from http import HTTPStatus
from typing import TypeGuard

from claude_agent_sdk import ResultError, ResultMessage
from claude_agent_sdk.types import RateLimitInfo
from pydantic_ai.exceptions import (
    ModelConnectionError,
    ModelContextWindowExceededError,
    ModelHTTPError,
    ModelQuotaExceededError,
    ModelRateLimitError,
    ModelServerError,
    ModelUnavailableError,
)

from teatree.core.modelkit.task_failure_taxonomy import (
    CONTEXT_EXHAUSTED_MARKER,
    MISSING_CONVERSATION_PHRASE,
    RESULT_ERROR_MARKER,
    RESUME_REFUSED_PHRASE,
)
from teatree.llm.anthropic_limits import (
    LimitCause,
    LimitMatch,
    classify_limit,
    classify_rate_limit_type,
    provider_budget_match,
)

#: Prefix stamped on a genuine FAILED run's recorded reason. It is ALSO a transient
#: marker (:mod:`teatree.agents.outage_classifier`), so the bounded auto-requeue
#: sweep reopens such a run — which is right for an interruption and wrong for a
#: deliberate ceiling, so a ceiling breach carries its own named reason instead.
RESULT_ERROR_PREFIX = f"{RESULT_ERROR_MARKER} "

#: The terminal ``ResultMessage`` subtype a run carries when it ended because it
#: reached its own per-run turn ceiling — emitted by the ``claude`` CLI for the
#: ``ClaudeAgentOptions.max_turns`` cap (``AGENT_MAX_TURNS``) and stamped by
#: :mod:`teatree.agents.pydantic_ai_session` for that lane's ``UsageLimits`` request
#: cap (``PYDANTIC_AI_REQUEST_LIMIT``). ONE subtype for one meaning, so both lanes
#: land in the same branch. It distinguishes "the run was cut off at its ceiling"
#: from every other failed result, so a cap is never mistaken for an ordinary error
#: — nor an ordinary error laundered into a cap.
TURN_CEILING_SUBTYPE = "error_max_turns"

#: How the API and the ``claude`` CLI word a request that no longer fits the model's context window.
CONTEXT_EXHAUSTION_PHRASES = (
    "prompt is too long",
    "input is too long for requested model",
    "input length and `max_tokens` exceed context limit",
)

#: The wording OpenAI-compatible routers add; read only beside a 400 or 413, since a CLI result text can mention them.
_ROUTER_CONTEXT_PHRASES = (*CONTEXT_EXHAUSTION_PHRASES, "context window", "context length", "too many tokens")

_REFUSED_SIZE = re.compile(r"(\d+) tokens > \d+ maximum", re.IGNORECASE)

#: The ``SystemMessage`` subtype the CLI streams when ``fallback_model`` took over a refused request.
MODEL_FALLBACK_SUBTYPE = "model_fallback"

#: The ``SystemMessage`` subtype the CLI streams after it compacted the conversation.
COMPACT_BOUNDARY_SUBTYPE = "compact_boundary"


class ProviderFailure(StrEnum):
    """What a provider's refusal means, the one reading every route and both lanes' results share.

    ``AUTH`` is the credential refused outright — a router key at its cycle spend limit, a revoked or
    wrong key, a lapsed lease. It never clears within a turn and no Anthropic phrase names it, so the
    status is the only signal (an OpenAI-compatible router's ``403 access_denied: token cycle spend
    limit reached`` matches nothing in the phrase table).
    """

    AUTH = "auth"
    QUOTA = "quota"
    RATE_LIMIT = "rate_limit"
    UNAVAILABLE = "unavailable"
    SERVER = "server"
    CONNECTION = "connection"
    NOT_FOUND = "not_found"
    CONTEXT_LENGTH = "context_length"
    OTHER = "other"

    @property
    def transient(self) -> bool:
        return self in {
            ProviderFailure.RATE_LIMIT,
            ProviderFailure.UNAVAILABLE,
            ProviderFailure.SERVER,
            ProviderFailure.CONNECTION,
        }

    @property
    def fails_over(self) -> bool:
        return self.transient or self is ProviderFailure.NOT_FOUND

    @classmethod
    def of_status(cls, status: int | None) -> "ProviderFailure":
        if status in _STATUS_FAILURES:
            return _STATUS_FAILURES[status]
        return cls.SERVER if status in _SERVER_STATUSES else cls.OTHER

    @classmethod
    def of(cls, error: BaseException) -> "ProviderFailure":
        status = error.status_code if isinstance(error, ModelHTTPError) else None
        text = str(error).casefold()
        if isinstance(error, ModelContextWindowExceededError) or (
            status in _CONTEXT_STATUSES and any(phrase in text for phrase in _ROUTER_CONTEXT_PHRASES)
        ):
            return cls.CONTEXT_LENGTH
        typed = next((failure for kind, failure in _TYPED_FAILURES if isinstance(error, kind)), None)
        return typed or cls.of_status(status)

    @classmethod
    def status_of(cls, error: BaseException) -> int | None:
        if isinstance(error, ModelHTTPError):
            return error.status_code
        return _STATUS_OF_FAILURE.get(cls.of(error))


_STATUS_FAILURES: dict[int, ProviderFailure] = {
    HTTPStatus.UNAUTHORIZED: ProviderFailure.AUTH,
    HTTPStatus.FORBIDDEN: ProviderFailure.AUTH,
    HTTPStatus.PAYMENT_REQUIRED: ProviderFailure.QUOTA,
    HTTPStatus.NOT_FOUND: ProviderFailure.NOT_FOUND,
    HTTPStatus.REQUEST_TIMEOUT: ProviderFailure.CONNECTION,
    HTTPStatus.TOO_EARLY: ProviderFailure.RATE_LIMIT,
    HTTPStatus.TOO_MANY_REQUESTS: ProviderFailure.RATE_LIMIT,
    HTTPStatus.SERVICE_UNAVAILABLE: ProviderFailure.UNAVAILABLE,
    529: ProviderFailure.UNAVAILABLE,
}
_SERVER_STATUSES = range(HTTPStatus.INTERNAL_SERVER_ERROR, 600)
_CONTEXT_STATUSES = frozenset({HTTPStatus.BAD_REQUEST, HTTPStatus.CONTENT_TOO_LARGE})
_TYPED_FAILURES: tuple[tuple[type[Exception], ProviderFailure], ...] = (
    (ModelQuotaExceededError, ProviderFailure.QUOTA),
    (ModelRateLimitError, ProviderFailure.RATE_LIMIT),
    (ModelUnavailableError, ProviderFailure.UNAVAILABLE),
    (ModelServerError, ProviderFailure.SERVER),
    (ModelConnectionError, ProviderFailure.CONNECTION),
)
_STATUS_OF_FAILURE: dict[ProviderFailure, int] = {
    ProviderFailure.QUOTA: HTTPStatus.PAYMENT_REQUIRED,
    ProviderFailure.RATE_LIMIT: HTTPStatus.TOO_MANY_REQUESTS,
    ProviderFailure.UNAVAILABLE: HTTPStatus.SERVICE_UNAVAILABLE,
    ProviderFailure.SERVER: HTTPStatus.INTERNAL_SERVER_ERROR,
}
#: Where a credential expiry reads: the status a run's own lapsed lease ends with.
UNAUTHENTICATED_STATUS = HTTPStatus.UNAUTHORIZED


def error_result_reason(message: ResultMessage | None) -> str | None:
    """Return a failure reason when the run did NOT complete cleanly, else ``None``.

    A missing terminal ``ResultMessage`` (the stream ended before the CLI emitted
    one) and a ``ResultMessage(is_error=True)`` that is NOT a usage-limit message
    are both genuine FAILED runs: they must record a failed attempt
    carrying the CLI's own ``result`` / ``errors`` / ``api_error_status``, never
    be laundered into a completion that advances the ticket FSM over a failed run.
    Called only AFTER :func:`limit_match` has already claimed a limit error, so a
    limit message never reaches here.
    """
    if message is None:
        return f"{RESULT_ERROR_PREFIX}no terminal ResultMessage — the run ended without completing"
    if not message.is_error:
        return None
    detail = str(message.result or "").strip()
    if not detail and message.errors:
        detail = "; ".join(str(err) for err in message.errors)
    status = message.api_error_status
    parts = [f"subtype={message.subtype}"]
    if status:
        parts.append(f"api_error_status={status}")
    if detail:
        parts.append(detail)
    return RESULT_ERROR_PREFIX + " — ".join(parts)


def _message_text(message: ResultMessage) -> str:
    return " ".join([str(message.result or ""), *(message.errors or [])])


def is_context_exhaustion(message: ResultMessage | None) -> bool:
    """Whether a failed run ended because its context window filled — how a long uncompacted run ends."""
    if message is None or not message.is_error:
        return False
    text = _message_text(message).casefold()
    return any(phrase in text for phrase in CONTEXT_EXHAUSTION_PHRASES)


def context_exhaustion_tokens(message: ResultMessage | None) -> int | None:
    """The size the API refused, from its ``N tokens > M maximum`` wording; ``None`` when it names none."""
    if message is None or not is_context_exhaustion(message):
        return None
    refused = _REFUSED_SIZE.search(_message_text(message))
    return int(refused[1]) if refused else None


def context_exhaustion_reason(message: ResultMessage | None) -> str:
    """The recorded reason for a full context window: a retried kind, so the run re-dispatches fresh."""
    detail = (error_result_reason(message) or "").removeprefix(RESULT_ERROR_PREFIX)
    return f"{RESULT_ERROR_PREFIX}{CONTEXT_EXHAUSTED_MARKER} — {detail}"


def is_refused_resume(message: ResultMessage | None) -> TypeGuard[ResultMessage]:
    """Whether a clean result reports no assistant turn."""
    return message is not None and not message.is_error and not message.num_turns


def refused_resume_reason(message: ResultMessage) -> str:
    """The recorded reason for a resumed run whose terminal result reports no turn; retry fresh."""
    return f"{RESULT_ERROR_PREFIX}{CONTEXT_EXHAUSTED_MARKER} — subtype={message.subtype} — {RESUME_REFUSED_PHRASE}"


def is_missing_conversation(exc: BaseException) -> bool:
    """Whether *exc*, or an exception it was raised from, is the CLI refusing a resume it holds no transcript for."""
    current: BaseException | None = exc
    while current is not None:
        if isinstance(current, ResultError):
            text = " ".join([str(current), str(current.result or ""), *current.errors]).casefold()
            if MISSING_CONVERSATION_PHRASE in text:
                return True
        current = current.__cause__ or current.__context__
    return False


def missing_conversation_reason(session_id: str) -> str:
    """The recorded reason for a resume whose conversation is gone: a refused resume, so the retry starts fresh."""
    detail = f"{RESUME_REFUSED_PHRASE} — {MISSING_CONVERSATION_PHRASE}: {session_id}"
    return f"{RESULT_ERROR_PREFIX}{CONTEXT_EXHAUSTED_MARKER} — {detail}"


def limit_match(
    message: ResultMessage | None,
    standing_rejection: RateLimitInfo | None = None,
    *,
    metered_transport: bool = False,
    personal: bool = False,
    provider_error: str = "",
) -> LimitMatch | None:
    """Return the classified :class:`LimitMatch`, or ``None`` when not a limit error.

    Keyed on ``is_error`` so a healthy result whose text merely discusses limits
    is never flagged. A run that ended at its OWN ceiling
    (:data:`TURN_CEILING_SUBTYPE`) is never a provider window on either lane, by
    that subtype's contract, so it short-circuits to ``None`` BEFORE any
    text matching: the vendor's ``UsageLimitExceeded`` message names its own docs
    ("see the docs on usage limits ..."), and phrase-matching that prose would
    sort a self-imposed request cap into ``SUBSCRIPTION_SESSION`` and PARK a run
    that must be recorded FAILED. Structured cause first, prose only as a
    fallback — the same order the typed ``rate_limit_type`` branch below uses.

    An :attr:`ProviderFailure.AUTH` status is read NEXT, ahead of both the typed
    window and the prose: the provider has refused the credential, which is a fact about
    the transport rather than about any Anthropic window, and on a non-Anthropic router
    the body is not this vocabulary at all. A body that names a spend stop keeps the more
    specific provider-budget cause, whose park horizon is the longer one, and a body carrying the
    login-not-allowed code keeps that cause, so the run moves to another login.

    When the run IS an error and the stream capture left a rejection standing
    (a :class:`~claude_agent_sdk.types.RateLimitInfo`), classify from its TYPED
    ``rate_limit_type`` window (unambiguous structured data — a ``seven_day_opus``
    is the WEEKLY cause, never a 5-hour one); otherwise fall back to phrase-matching
    the agent's final ``result`` string. On the CLI lane that prose names a limit only when the CLI marked the
    run's API-error message (*provider_error*) or reported a status, since a crashed run's result can be the
    agent's own narration; a content block still stops the run either way. Either way
    :func:`~teatree.llm.anthropic_limits.classify_limit` sorts it into its distinct
    cause (API-credit / subscription-session / subscription-weekly / rate-limit / provider-budget),
    so a credit-empty key is never reported as a subscription quota.

    On a *metered_transport* (the ``pydantic_ai`` lane talking to the provider directly) the HTTP status
    then decides what prose cannot: a 402 is a provider budget and a 429 a rate limit even when the body
    carries no known wording. A body that names a spend stop stays the more specific budget cause. A personal
    login also treats a bare HTTP 429 as a rate limit on its own pool.
    """
    if message is None or not message.is_error:
        return None
    if message.subtype == TURN_CEILING_SUBTYPE:
        return None
    if ProviderFailure.of_status(message.api_error_status) is ProviderFailure.AUTH:
        named = classify_limit(str(message.result or ""))
        if named is not None and named.cause in {LimitCause.PROVIDER_BUDGET, LimitCause.LOGIN_NOT_ALLOWED}:
            return named
        return LimitMatch(phrase=f"http {message.api_error_status}", cause=LimitCause.PROVIDER_ACCESS_DENIED)
    if standing_rejection is not None:
        typed = classify_rate_limit_type(standing_rejection.rate_limit_type)
        if typed is not None:
            return typed
    return _prose_match(message, metered_transport=metered_transport, personal=personal, provider_error=provider_error)


def _prose_match(
    message: ResultMessage, *, metered_transport: bool, personal: bool, provider_error: str
) -> LimitMatch | None:
    """The limit the result prose names, on the CLI lane only beside the CLI's own API-error mark or a status."""
    text = str(message.result or "")
    matched = classify_limit(text)
    if metered_transport:
        return _status_match(message.api_error_status, text, matched, metered=True)
    marked = bool(provider_error) or message.api_error_status is not None
    prose = matched if matched is None or marked or matched.cause is LimitCause.LEAK_BLOCKED else None
    return _status_match(message.api_error_status, text, prose, metered=False) if personal else prose


def _status_match(status: int | None, text: str, matched: LimitMatch | None, *, metered: bool) -> LimitMatch | None:
    """Complete a personal or metered limit from its HTTP status when the provider gives no specific cause."""
    names_a_budget = matched is not None and matched.cause is LimitCause.PROVIDER_BUDGET
    failure = ProviderFailure.of_status(status)
    if metered and failure is ProviderFailure.QUOTA and not names_a_budget:
        return provider_budget_match(f"http {status}", text)
    if failure is ProviderFailure.RATE_LIMIT and matched is None:
        return LimitMatch(phrase=f"http {status}", cause=LimitCause.RATE_LIMIT)
    return matched


__all__ = [
    "CONTEXT_EXHAUSTION_PHRASES",
    "MODEL_FALLBACK_SUBTYPE",
    "RESULT_ERROR_PREFIX",
    "TURN_CEILING_SUBTYPE",
    "UNAUTHENTICATED_STATUS",
    "ProviderFailure",
    "context_exhaustion_reason",
    "context_exhaustion_tokens",
    "error_result_reason",
    "is_context_exhaustion",
    "is_missing_conversation",
    "is_refused_resume",
    "limit_match",
    "missing_conversation_reason",
    "refused_resume_reason",
]
