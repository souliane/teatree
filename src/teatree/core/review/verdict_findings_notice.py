"""What the owner is told about a recorded verdict's findings: posted, withheld, or blocked by the on-behalf gate."""

import hashlib

import httpx

from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.review.verdict_findings import render_findings_text
from teatree.utils.run import CommandFailedError

_TRANSIENT_KIND = "transient"


def tell_owner_of_hold(verdict: ReviewVerdict, headline: str, *, state: str, refusal: str | Exception = "") -> None:
    """DM the owner what became of a HOLD's findings, once per verdict, state and kind of refusal."""
    if verdict.verdict == ReviewVerdict.Verdict.HOLD:
        tell_owner_once_per_refusal_kind(verdict, headline, kind=f"review-hold-{state}", refusal=refusal)


def _leading_clause(text: str) -> str:
    return " ".join(text.partition(": ")[0].split()).casefold()


def _http_status(chain: tuple[BaseException, ...]) -> int | None:
    structured = (link.response.status_code for link in chain if isinstance(link, httpx.HTTPStatusError))
    named = (link.http_status for link in chain if isinstance(link, CommandFailedError))
    return next((status for status in (*structured, *named) if status is not None), None)


def _refusal_kind(refusal: str | Exception) -> str:
    """Two lasting refusals never share a kind: a 4xx is named by its status, and every 5xx or timeout is one kind."""
    from teatree.core.connector_probes import is_transient, is_transient_status
    from teatree.utils.exception_chain import exception_chain

    if isinstance(refusal, str):
        return _leading_clause(refusal)
    chain = tuple(exception_chain(refusal))
    status = _http_status(chain)
    transient = any(map(is_transient, chain)) if status is None else is_transient_status(status)
    if transient:
        return _TRANSIENT_KIND
    named = " <- ".join(f"{type(link).__name__}: {_leading_clause(str(link))}" for link in chain)
    return named if status is None else f"{named}: http {status}"


def tell_owner_once_per_refusal_kind(
    verdict: ReviewVerdict, headline: str, *, kind: str, refusal: str | Exception
) -> None:
    """DM the owner *headline* once for each kind of *refusal*, so a brief kind never hides a later lasting one."""
    category = hashlib.sha256(_refusal_kind(refusal).encode()).hexdigest()[:16]
    tell_owner_findings(verdict, headline, key=f"{kind}:{verdict.pk}:{category}")


def tell_owner_findings(verdict: ReviewVerdict, headline: str, *, key: str) -> None:
    """DM the owner *headline* and the findings — a block must not also hide them.

    Best-effort: a messaging outage must not turn a gate block into a crash that
    loses the block reason the caller is about to report.
    """
    from teatree.core.modelkit.notify_policy import NotifyAudience
    from teatree.core.notify import NotifyKind, notify_user

    try:
        notify_user(
            f"{headline}\n{render_findings_text(verdict)}",
            kind=NotifyKind.INFO,
            idempotency_key=key,
            audience=NotifyAudience.ADMIN_DELIVERY,
        )
    except Exception:  # noqa: BLE001 — the DM is the fallback channel, never the failure mode
        return
