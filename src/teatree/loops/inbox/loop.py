"""Inbox mini-loop definition.

High-cadence (1m default) scanners that read inbound surfaces: Slack
mentions/DMs, the Slack listener-downtime catch-up, RED CARD signals, Notion view
items, GitLab group-webhook events from Pub/Sub. Default cadence is short because
user-facing inbox lag is felt within seconds.
"""

from typing import TYPE_CHECKING

from teatree.core.connector_keys import Connector
from teatree.loops.base import LoopDeterminism, LoopReach, MiniLoop

if TYPE_CHECKING:
    from teatree.core.backend_factory import OverlayBackends
    from teatree.core.backend_protocols import MessagingBackend
    from teatree.loop.job_identity import _ScannerJob
    from teatree.loop.scanners.notion_view import NotionLike


def _build_jobs(
    *,
    backends: "list[OverlayBackends] | None" = None,
    notion_client: "NotionLike | None" = None,
    messaging: "MessagingBackend | None" = None,
    **_: object,
) -> "list[_ScannerJob]":
    """Consume the per-overlay ``Domain.INBOX`` slice plus the global notion job.

    ``Domain.INBOX`` owns the per-overlay inbound Slack scanners
    (mentions / ask-reply / review-intent / red-card) and excludes
    ``review_nag`` — the followup mini-loop is its single owner, so the registry
    fan-out emits one nag per tick, matching the legacy fan-out. The notion view
    scanner is global / ad-hoc, so it stays wired here; the single-overlay
    messaging path delegates to the shared
    :func:`teatree.loop.domain_jobs.single_overlay_messaging_jobs` SSOT so it
    cannot drift from the per-overlay inbound set. The GitLab-events job is
    global too and exists only while ``gitlab_events_subscription`` is non-empty.
    Every overlay on the Slack backend also gets one listener-downtime catch-up job.
    The owner-reply drain is built first and the rate-capped GitLab pull last: the scan pool runs
    the jobs side by side, and when it has fewer workers than jobs the drain is the one that starts.
    The owner-card mirror follows the drains, so a new card has its Slack thread within this loop's minute.
    """
    from teatree.backends.slack.bot import SlackBotBackend
    from teatree.loop.domain_jobs import jobs_for_domain, owner_card_mirror_job, single_overlay_messaging_jobs
    from teatree.loop.global_scanner_factories import _gitlab_events_scanner
    from teatree.loop.job_identity import Domain, _ScannerJob
    from teatree.loop.scanners import NotionViewScanner
    from teatree.loops.slack_inbound import slack_catch_up_job, wake_on_record

    jobs: list[_ScannerJob] = []
    if backends:
        all_backends = tuple(backends)
        for backend in backends:
            jobs.extend(wake_on_record(jobs_for_domain(Domain.INBOX, backend, all_backends=all_backends)))
            if isinstance(backend.messaging, SlackBotBackend):
                jobs.append(_ScannerJob(scanner=slack_catch_up_job(backend.name), overlay=backend.name))
    elif messaging is not None:
        jobs.extend(wake_on_record(single_overlay_messaging_jobs(messaging)))
    jobs.append(owner_card_mirror_job())
    if notion_client is not None:
        jobs.append(_ScannerJob(scanner=NotionViewScanner(client=notion_client), overlay=""))
    if (gitlab_events := _gitlab_events_scanner()) is not None:
        jobs.append(_ScannerJob(scanner=gitlab_events, overlay=""))
    return jobs


def _status_detail() -> str:
    from teatree.loops.inbox.status import inbox_status

    return inbox_status()


MINI_LOOP = MiniLoop(
    name="inbox",
    default_cadence_seconds=60,  # 1 minute — inbox lag is user-visible
    build_jobs=_build_jobs,
    declared_reach=frozenset({LoopReach.INGRESS, LoopReach.COLLEAGUE}),
    determinism=LoopDeterminism.AI,
    connectors=frozenset({Connector.MESSENGER, Connector.NOTION}),
    status_detail=_status_detail,
)
