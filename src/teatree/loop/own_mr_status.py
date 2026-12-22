"""Fold each tick's open own merge requests into the ``OwnMrStatus`` ledger."""

import datetime as dt
from collections.abc import Iterable, Mapping

from django.utils import timezone

from teatree.core.models import OwnMrDecision, OwnMrObservation, OwnMrStatus
from teatree.loop.open_prs import OPEN_PR_SIGNAL_KINDS
from teatree.loop.own_mr_fix_rounds import fix_claim_held, owner_asked_at_bound, round_in_flight, rounds_spent
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.own_mr_pipeline import FAILED_KIND


def record_own_mr_status(signals: Iterable[ScanSignal], *, now: dt.datetime | None = None) -> None:
    own = [signal for signal in signals if signal.kind in OPEN_PR_SIGNAL_KINDS and signal.payload.get("url")]
    if not own:
        return
    moment = now or timezone.now()
    for signal in own:
        OwnMrStatus.objects.record(_observation(signal), now=moment)
    OwnMrStatus.objects.forget_departed(now=moment)


def _observation(signal: ScanSignal) -> OwnMrObservation:
    payload = signal.payload
    url, head_sha, status = str(payload["url"]), str(payload.get("head_sha") or ""), str(payload.get("status") or "")
    red = signal.kind == FAILED_KIND
    decision, reason = _decision(url, head_sha, status, red=red)
    ci_facts = payload.get("ci_facts")
    facts = {**(ci_facts if isinstance(ci_facts, Mapping) else {}), **_merge_facts(payload.get("raw"))}
    return OwnMrObservation(
        pr_url=url,
        head_sha=head_sha,
        ci_status=status,
        red=red,
        decision=decision,
        reason=reason,
        overlay=str(payload.get("overlay") or ""),
        facts=facts or None,
    )


def _merge_facts(raw: object) -> dict[str, object]:
    if not isinstance(raw, Mapping):
        return {}
    state: dict[str, object] = {}
    if status := raw.get("detailed_merge_status") or raw.get("mergeable_state"):
        state["merge_status"] = str(status)
    if isinstance(conflicts := raw.get("has_conflicts"), bool):
        state["conflicts"] = conflicts
    return {"merge_state": state} if state else {}


def _decision(url: str, head_sha: str, status: str, *, red: bool) -> tuple[OwnMrDecision, str]:
    if not red:
        return OwnMrDecision.NO_ACTION, status or "no pipeline"
    if round_in_flight(url):
        return OwnMrDecision.ROUND_IN_FLIGHT, f"round {rounds_spent(url)} in flight"
    if owner_asked_at_bound(url, head_sha):
        return OwnMrDecision.OWNER_CARD, "bound reached, card posted"
    if fix_claim_held({"url": url, "head_sha": head_sha}):
        return OwnMrDecision.NO_ACTION, f"round {rounds_spent(url)} finished, head unchanged"
    return OwnMrDecision.NO_ACTION, "no round created"
