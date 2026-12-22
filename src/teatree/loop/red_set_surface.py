"""Gather the open red PR set from the tick's own signals and announce it ONCE.

The live half of :mod:`teatree.loop.red_set_report`. It reads the sweep's emitted
signals rather than re-listing PRs, so the report is computed from the exact
snapshot the merge decision was made on and costs no second forge read per PR —
the sweep already classified each PR's failing REQUIRED checks through the shared
§17.4.3 classifier, and stamps them on the signal. The only live read is one
``main`` pipeline query per repo, which is the single boolean that
reframes the whole board.

When at least two distinct PRs fail checks that also failed on the default branch,
the report is sent by DM. Its signature deduplicates repeat observations. Other
reports are logged only. A red ``main`` also gets one repair task per red head
(:mod:`teatree.loop.default_branch_repair`). This module never changes or decides a merge.

Every failure is swallowed: an unreachable forge, a missing overlay, a broken DM
transport or a malformed payload must degrade to a quiet tick, never abort one.
"""

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from teatree import forge_credentials
from teatree.backends.gitlab.ci import GATING_PIPELINE_SOURCES, PUSH_SOURCE, latest_pipeline
from teatree.backends.gitlab.overlay_api import gitlab_api_for
from teatree.loop import default_branch_repair
from teatree.loop.red_set_report import PrRedRecord, RedSetReport, analyse_red_set
from teatree.loop.scanners.base import ScanSignal, SignalPayload
from teatree.loop.scanners.pr_sweep_types import GITLAB_PIPELINE_CHECK_NAME

logger = logging.getLogger(__name__)

__all__ = ["MainRead", "record_red_set"]

_SWEEP_PREFIX = "pr_sweep."

#: The branch every red PR is cut from.
_MAIN_BRANCH = "main"


@dataclass(frozen=True, slots=True)
class MainRead:
    """``main``'s failing check names (``None`` when they could not be established) and the head they were read at."""

    failing: frozenset[str] | None
    head: str = ""


type MainChecks = Callable[..., MainRead]
type CycleNotifier = Callable[..., None]


def record_red_set(
    signals: Iterable[ScanSignal],
    *,
    main_checks: MainChecks | None = None,
    notify: CycleNotifier | None = None,
) -> list[RedSetReport]:
    """Fold this tick's sweep signals into one set-level report per repo.

    Returns the reports (empty on the common path — no open PR is red).
    """
    try:
        grouped = _group(signals)
        if not grouped:
            return []
        probe = main_checks or _default_main_checks
        return [
            report
            for (slug, overlay), records in sorted(grouped.items())
            if (report := _report_for(slug=slug, overlay=overlay, records=records, probe=probe, notify=notify))
        ]
    except Exception:
        logger.exception("red_set: cross-PR report failed")
        return []


def _report_for(
    *,
    slug: str,
    overlay: str,
    records: list[PrRedRecord],
    probe: MainChecks,
    notify: CycleNotifier | None,
) -> RedSetReport | None:
    main = _main_read(slug=slug, overlay=overlay, probe=probe)
    if main.failing:
        _repair(slug=slug, overlay=overlay, main=main)
    report = analyse_red_set(slug=slug, main_failing=main.failing, records=records)
    if report is None:
        return None
    logger.info(
        "red_set %s (%s): verdict=%s over %d red PR(s)",
        slug,
        overlay,
        report.verdict.value,
        len(report.records),
    )
    if report.warrants_announcement():
        _announce(report, notify or _default_notify)
    return report


def _main_read(*, slug: str, overlay: str, probe: MainChecks) -> MainRead:
    """``main``'s read; its failing names are ``None`` when they could not be established.

    A probe that RAISES is the same condition as one that reports it cannot tell,
    so it degrades to ``None`` — never to an empty set, which would read as a
    green ``main`` and hide a red the whole board inherits.
    """
    try:
        return probe(slug=slug, overlay=overlay)
    except Exception:
        logger.exception("red_set: main pipeline probe failed for %s — treating as indeterminate", slug)
        return MainRead(None)


def _repair(*, slug: str, overlay: str, main: MainRead) -> None:
    try:
        default_branch_repair.queue_default_branch_repair(
            slug=slug, overlay=overlay, head=main.head, failing=main.failing or ()
        )
    except Exception:
        logger.exception("red_set: could not queue the repair of %s's default branch", slug)


def _announce(report: RedSetReport, notify: CycleNotifier) -> None:
    try:
        notify(text=report.render(), idempotency_key=f"pr_sweep_red_set:{report.signature()}")
    except Exception:
        logger.exception("red_set: failed to announce the set-level claim on %s", report.slug)


def _group(signals: Iterable[ScanSignal]) -> dict[tuple[str, str], list[PrRedRecord]]:
    grouped: dict[tuple[str, str], list[PrRedRecord]] = {}
    for signal in signals:
        if not signal.kind.startswith(_SWEEP_PREFIX):
            continue
        if (decoded := _decode(signal.payload)) is not None:
            key, record = decoded
            grouped.setdefault(key, []).append(record)
    return grouped


def _decode(payload: SignalPayload) -> tuple[tuple[str, str], PrRedRecord] | None:
    """One sweep signal as a ``((slug, overlay), record)`` pair, or ``None`` when it is not red.

    Grouped by the fully-qualified ``(slug, overlay)`` key: two overlays watching
    a repo of the same name read it under different tokens and must never have
    their red sets merged into one claim.
    """
    slug = str(payload.get("slug") or "")
    pr_id = payload.get("pr_id")
    failing = payload.get("failing_required")
    if not slug or not isinstance(pr_id, int) or not isinstance(failing, list | tuple) or not failing:
        return None
    record = PrRedRecord(
        ref=f"{slug}#{pr_id}",
        failing=frozenset(str(name) for name in failing),
        base_current=bool(payload.get("base_current", True)),
        url=str(payload.get("url") or ""),
    )
    return (slug, str(payload.get("overlay") or "")), record


def _default_main_checks(*, slug: str, overlay: str) -> MainRead:
    """The check names ``main`` is failing: the one ``pipeline`` check when its latest pipeline failed.

    Only the latest pipeline a push started is asked for, so a scheduled or hand-started lane on ``main``
    never stands in for the commit's own. ``None`` on ANY read failure (no credential, transport fault,
    no pipeline), while that pipeline is still running or was cancelled, and when the forge answers with
    another lane anyway, so an unreadable ``main`` is never mistaken for a green or a red one.
    """
    resolution = forge_credentials.resolve_named_overlay_token(overlay, credential="gitlab_token")
    if resolution.state is not forge_credentials.ForgeTokenState.TOKEN:
        logger.warning(
            "red_set: %s is %s for %s: %s; not reading main's pipeline",
            resolution.setting,
            resolution.state.value,
            slug,
            resolution.detail,
        )
        return MainRead(None)
    try:
        latest = latest_pipeline(
            gitlab_api_for(resolution), f"projects/{quote(slug, safe='')}", _MAIN_BRANCH, source=PUSH_SOURCE
        )
    except (httpx.HTTPError, ValueError):
        logger.warning("red_set: could not read main's pipeline for %s", slug, exc_info=True)
        return MainRead(None)
    if not latest or latest.get("source") not in GATING_PIPELINE_SOURCES:
        return MainRead(None)
    status, head = latest.get("status"), str(latest.get("sha") or "")
    if status == "failed":
        return MainRead(frozenset({GITLAB_PIPELINE_CHECK_NAME}), head)
    return MainRead(frozenset() if status == "success" else None, head)


def _default_notify(*, text: str, idempotency_key: str) -> None:
    from teatree.core.modelkit.notify_policy import NotifyAudience
    from teatree.core.notify import NotifyKind
    from teatree.messaging import notify_with_fallback

    notify_with_fallback(
        text=text,
        kind=NotifyKind.INFO,
        idempotency_key=idempotency_key,
        audience=NotifyAudience.ADMIN_ESCALATION,
    )
