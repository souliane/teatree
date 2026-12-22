from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from django.utils import timezone

from teatree.core.backend_protocols import HEAD_SHA_UNREADABLE, CodeHostBackend
from teatree.core.intake.forge_payload import web_page_of
from teatree.core.merge import normalize_repo_slug
from teatree.core.modelkit.gate_registry import FACTORY_MERGED, get_resolver
from teatree.core.models import EscalationRequest, MergeAudit, PullRequest
from teatree.core.self_forge_identities import declared_identities_for_url
from teatree.loop.scanners.base import PartialScanError, ScannerError, ScannerErrorClass, ScanSignal
from teatree.loop.scanners.pr_sweep_decision import head_review_state
from teatree.types import RawAPIDict

WINDOW = timedelta(hours=48)
RECORD_GRACE = timedelta(minutes=3)


def _parsed(stamp: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def factory_merged(slug: str, pr_id: int) -> bool:
    """Whether the factory sent the merge itself: the forge's merger cannot tell, as the factory may act as a person."""
    return bool(get_resolver(FACTORY_MERGED)(slug=slug, pr_id=pr_id))


@dataclass(slots=True)
class UnauditedMergeScanner:
    host: CodeHostBackend
    repos: tuple[str, ...]
    overlay: str
    owner_logins: tuple[str, ...]
    name: str = "unaudited_merge"

    def scan(self, *, now: datetime | None = None) -> list[ScanSignal]:
        current = now or timezone.now()
        since = (current - WINDOW).isoformat(timespec="seconds")
        signals: list[ScanSignal] = []
        failures: list[str] = []
        for repo in self.repos:
            slug = normalize_repo_slug(repo)
            try:
                merged = self._read(slug, self.host.list_merged_prs_since, repo=slug, since=since)
            except ScannerError as exc:
                failures.append(exc.detail)
                continue
            for raw in merged:
                try:
                    signal = self._assess(slug, raw, now=current)
                except ScannerError as exc:
                    failures.append(exc.detail)
                else:
                    if signal:
                        signals.append(signal)
        signals.extend(self._still_owed({str(signal.payload["merged_sha"]) for signal in signals}))
        if failures:
            raise PartialScanError(scanner=self.name, detail="; ".join(failures), signals=signals)
        return signals

    def _still_owed(self, emitted: set[str]) -> list[ScanSignal]:
        """Alerts the owner has not received yet, however old the merge: the statusline keeps naming them.

        The look-back window only finds merges; once an alert is recorded as owed it stays owed past the window
        until it is sent or the merge gets its audit, so a long model outage cannot lose it.
        """
        owed: list[ScanSignal] = []
        for request in EscalationRequest.objects.unsent_alerts():
            payload = request.private_context.get("signal")
            if not isinstance(payload, dict) or payload.get("overlay") != self.overlay:
                continue
            sha = str(payload.get("merged_sha", ""))
            if sha in emitted or MergeAudit.objects.filter(merged_sha__iexact=sha).exists():
                continue
            ref = f"{payload['slug']}#{payload['pr_id']}"
            owed.append(
                ScanSignal(
                    kind="merge.unaudited",
                    summary=f"ALERT: {ref} merged without an audit; confirm intent or revert",
                    payload=payload,
                )
            )
        return owed

    def _assess(self, slug: str, raw: RawAPIDict, *, now: datetime) -> ScanSignal | None:
        pr_id = raw.get("number") or raw.get("iid")
        url = web_page_of(raw)
        if not isinstance(pr_id, int) or not url:
            raise self._unreadable(detail=f"{slug}: malformed merged PR entry")
        if MergeAudit.objects.filter(repo_slug__iexact=slug, clear__pr_id=pr_id).exists():
            return None
        sent = factory_merged(slug, pr_id)
        if not sent and not PullRequest.objects.delivery_tracked(slug=slug, pr_id=pr_id, pr_url=url):
            return None
        ref = f"{slug}#{pr_id}"
        state = self._read(ref, self.host.fetch_pr_merge_state, slug=slug, pr_id=pr_id)
        sha = state.merge_commit_oid.strip().lower()
        merged_at = _parsed(state.merged_at)
        if not state.is_merged or not sha or merged_at is None:
            raise self._unreadable(detail=f"{ref}: merge state unreadable")
        if MergeAudit.objects.filter(merged_sha__iexact=sha).exists() or now - merged_at < RECORD_GRACE:
            return None
        if not (sent or self._a_factory_login_not_the_owners(url, state.merged_by)):
            return None
        head = self._read(ref, self.host.fetch_live_head_sha, slug=slug, pr_id=pr_id)
        if not head or head == HEAD_SHA_UNREADABLE:
            raise self._unreadable(detail=f"{ref}: head unreadable")
        review = head_review_state(slug=slug, pr_id=pr_id, head_sha=head)
        return ScanSignal(
            kind="merge.unaudited",
            summary=f"ALERT: {ref} merged without an audit; confirm intent or revert",
            payload={
                "slug": slug,
                "pr_id": pr_id,
                "url": url,
                "title": str(raw.get("title") or ""),
                "merged_sha": sha,
                "merged_by": state.merged_by or "unknown",
                "merged_at": state.merged_at,
                "independent_review_at_head": bool(review.standing_merge_safe),
                "hold_at_head": bool(review.held_verdicts),
                "overlay": self.overlay,
            },
        )

    def _a_factory_login_not_the_owners(self, url: str, merger: str) -> bool:
        # The factory may merge as the owner: a merge under the owner's login, or with no owner known, is the ledger's.
        owners = {login.strip().casefold() for login in self.owner_logins if login.strip()}
        factory = {login.strip().casefold() for login in declared_identities_for_url(url)}
        return bool(owners) and merger.strip().casefold() in factory - owners

    def _read[T](self, label: str, read: Callable[..., T], **arguments: object) -> T:
        try:
            return read(**arguments)
        except Exception as exc:
            raise self._unreadable(detail=f"{label}: {exc}") from exc

    def _unreadable(self, *, detail: str) -> ScannerError:
        return ScannerError(scanner=self.name, error_class=ScannerErrorClass.UNKNOWN, detail=detail)
