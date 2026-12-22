from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx
from django.apps import apps
from django.db import DatabaseError
from django.utils import timezone

from teatree.core.factory.health_signal import HealthSignal
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import ScannerError
from teatree.url_classify import repo_and_iid

if TYPE_CHECKING:
    from teatree.loop.scanners.slack_broadcasts import MrState, MrStateClassifier

_FINGERPRINT = "factory-broadcast-unreadable-links"
_KIND = "broadcast-unreadable-links"
_MISSING_SCOPE = "insufficient_scope"


@dataclass(frozen=True, slots=True)
class BroadcastLinks:
    states: "tuple[MrState, ...]"
    skipped: tuple[str, ...]

    @property
    def urls(self) -> tuple[str, ...]:
        return tuple(state.url for state in self.states)

    @property
    def decidable(self) -> bool:
        """An unreadable link may be open, so it is never the missing piece of an all-merged verdict."""
        return bool(self.states) and (not self.skipped or any(not state.merged for state in self.states))


def read_links(urls: Sequence[str], classify: "MrStateClassifier") -> BroadcastLinks:
    links = apps.get_model("ops", "UnreadableBroadcastLink").objects
    held = links.for_urls(urls)
    now = timezone.now()
    states: list[MrState] = []
    skipped: list[str] = []
    for url in urls:
        if url in held and not held[url].is_due(now):
            skipped.append(url)
            continue
        try:
            states.extend(classify([url]))
        except ScannerError as failure:
            refusal = _refusal_unreadable_for_its_token(url, failure)
            if refusal is None:
                raise
            links.remember(url, *refusal)
            skipped.append(url)
        else:
            if url in held:
                links.forget(url)
    return BroadcastLinks(states=tuple(states), skipped=tuple(skipped))


def _refusal_unreadable_for_its_token(url: str, failure: ScannerError) -> tuple[str, int] | None:
    parsed = repo_and_iid(url)
    cause = failure.__cause__
    if parsed is None or not isinstance(cause, httpx.HTTPStatusError):
        return None
    project, response = parsed[0], cause.response
    status = response.status_code
    if status == httpx.codes.NOT_FOUND:
        return project, status
    if status == httpx.codes.FORBIDDEN and not _names_missing_scope(response):
        return project, status
    return None


def _names_missing_scope(response: httpx.Response) -> bool:
    return _MISSING_SCOPE in response.headers.get("WWW-Authenticate", "") or _MISSING_SCOPE in response.text


def health_signals() -> list[HealthSignal]:
    try:
        links = apps.get_model("ops", "UnreadableBroadcastLink").objects.counted()
    except DatabaseError as exc:
        return [
            HealthSignal(
                fingerprint=_FINGERPRINT,
                severity="warning",
                kind=_KIND,
                overlay=FACTORY_OVERLAY,
                summary=f"the unreadable-link table could not be read, so those links are not being counted ({exc})",
            )
        ]
    if not links:
        return []
    per_repository = sorted(Counter(link.repository for link in links).items(), key=lambda item: (-item[1], item[0]))
    return [
        HealthSignal(
            fingerprint=_FINGERPRINT,
            severity="warning",
            kind=_KIND,
            overlay=FACTORY_OVERLAY,
            summary=(
                f"review-request links the bot cannot read: {len(links)} — "
                + ", ".join(f"{repository} ({count})" for repository, count in per_repository)
            ),
            evidence_url=links[0].url,
        )
    ]
