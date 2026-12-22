"""Scanner protocol + the structured ``ScanSignal`` record.

Each scanner returns a list of ``ScanSignal``s. The dispatcher reads the
``kind`` field to decide whether to act inline (fix-and-push, statusline
note, webhook trigger) or hand off to a phase agent.
"""

import datetime as dt
import re
from collections.abc import Callable, Sequence
from inspect import signature
from typing import TYPE_CHECKING

import httpx

from teatree.core.review.forge_actors import resolve_identities, resolve_pr_authors
from teatree.scan_signal import Scanner, ScanSignal, SignalPayload
from teatree.types import ScannerError, ScannerErrorClass
from teatree.utils.secrets import SecretStoreError

if TYPE_CHECKING:
    from teatree.core.self_forge_identities import MergeRequestAuthor

__all__ = [
    "ChannelIds",
    "PartialScanError",
    "ScanSignal",
    "Scanner",
    "ScannerError",
    "ScannerErrorClass",
    "SignalPayload",
    "channel_ids",
    "classify_failure_text",
    "classify_http_error",
    "hours_since",
    "ours_to_fix",
    "resolve_identities",
    "resolve_pr_authors",
]

type ChannelIds = Sequence[str] | Callable[[], Sequence[str]]


def channel_ids(channels: ChannelIds) -> Sequence[str]:
    """The channel ids a scanner reads; a reader is read on each call, so an unreadable list fails that scan alone."""
    return channels() if callable(channels) else channels


def hours_since(earlier: dt.datetime, *, now: dt.datetime) -> float:
    """Fractional hours from *earlier* to *now*.

    The shared cadence-gate primitive for the once-per-N-hours scanners
    (``backlog_sweep``, ``provision_smoke``,
    ``architectural_review``, ``scanning_news``): each guards its own never-run
    ``bootstrap`` case with a plain ``last_run_at is None`` check — which also
    narrows the nullable ``Max("session__started_at")`` aggregate to a concrete
    ``datetime`` — then calls this for the elapsed measurement. That replaces
    five copy-pasted ``(now - earlier).total_seconds() / 3600.0`` sites, each of
    which carried a ``# type: ignore[operator]`` only because the un-narrowed
    ``object``-typed operand defeated the subtraction's type check.
    """
    return (now - earlier).total_seconds() / 3600.0


def recent_iso_stamp(value: object, *, now: dt.datetime, window: dt.timedelta) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return dt.datetime.fromisoformat(value) > now - window
    except (TypeError, ValueError):
        return False


def ours_to_fix(url: str, author: str, *, authorship: "MergeRequestAuthor | None" = None) -> bool:
    """False when an overlay's ``review.not_ours_to_fix`` hook says a person, not the loop, fixes the pull request."""
    from teatree.core.overlay_loader import get_all_overlays

    hooks = (overlay.not_ours_to_fix for overlay in get_all_overlays().values())
    return not any(_fix_veto(hook, url, author, authorship) for hook in hooks if hook is not None)


def _fix_veto(hook: Callable[..., bool], url: str, author: str, authorship: "MergeRequestAuthor | None") -> bool:
    if authorship is not None:
        try:
            accepts_authorship = "authorship" in signature(hook).parameters
        except (TypeError, ValueError):
            accepts_authorship = False
        if accepts_authorship:
            return hook(url, author, authorship=authorship)
    return hook(url, author)


def classify_failure_text(text: str) -> ScannerErrorClass:
    """Classify a failed forge read's error text into a :class:`ScannerErrorClass`.

    Reads the well-known wording: auth failures (``401``), rate-limit messages
    (``rate limit``) and ``Retry-After`` headers on HTTP 403/429, and network failures
    (``dial tcp``, ``no such host``, ``Could not resolve``, ``HTTP 5xx``). Anything else
    falls through to :attr:`ScannerErrorClass.UNKNOWN` so the dispatcher still surfaces
    the failure rather than masking it.
    """
    lower = text.lower()
    rate_limit_markers = ("rate limit", "rate-limit", "secondary rate")
    network_markers = ("no such host", "could not resolve", "dial tcp", "network is unreachable")
    status = re.search(r"\bhttp ([1-5]\d\d)\b", lower)
    rate_limited_status = status is not None and status.group(1) in {"403", "429"}
    if any(marker in lower for marker in rate_limit_markers) or (
        rate_limited_status and ("remaining=0" in lower or "retry-after=" in lower)
    ):
        return ScannerErrorClass.RATE_LIMIT
    auth_text = re.sub(r"\b(?:remaining|retry-after)=\d+\b", "", lower)
    if re.search(r"(?<![\w:])401(?!\w|:\w)", auth_text):
        return ScannerErrorClass.AUTH
    server_error = status is not None and status.group(1).startswith("5")
    if server_error or any(marker in lower for marker in network_markers):
        return ScannerErrorClass.NETWORK
    return ScannerErrorClass.UNKNOWN


def _classify_status(status: int) -> ScannerErrorClass:
    if status in {httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN}:
        return ScannerErrorClass.AUTH
    if status == httpx.codes.TOO_MANY_REQUESTS:
        return ScannerErrorClass.RATE_LIMIT
    if status >= httpx.codes.INTERNAL_SERVER_ERROR:
        return ScannerErrorClass.NETWORK
    return ScannerErrorClass.UNKNOWN


def classify_http_error(exc: Exception) -> ScannerErrorClass:
    if isinstance(exc, SecretStoreError):
        return ScannerErrorClass.AUTH
    if isinstance(exc, httpx.HTTPStatusError):
        return _classify_status(exc.response.status_code)
    if isinstance(exc, httpx.HTTPError):
        return ScannerErrorClass.NETWORK
    return ScannerErrorClass.UNKNOWN


class PartialScanError(ScannerError):
    """A scanner failure that still hands over the signals read before it failed."""

    def __init__(self, *, scanner: str, detail: str, signals: list[ScanSignal]) -> None:
        super().__init__(scanner=scanner, error_class=ScannerErrorClass.UNKNOWN, detail=detail)
        self.signals = signals
