"""The one decision on the pipeline status of a merge request we authored: a manual wait, a red fix, or nothing."""

from teatree.core.modelkit.forge_readability import CHECKS_UNREADABLE
from teatree.core.models import RedMrFixAttempt
from teatree.core.models.own_mr_status import IN_PROGRESS_CI
from teatree.core.review.mr_ci_state import GREEN_STATUSES
from teatree.loop.scanners.base import ScanSignal, SignalPayload
from teatree.loop.scanners.own_mr_ci_facts import RedPipelineFacts, RedPipelineReader

#: Forge verdict to the pipeline-status vocabulary below; ``unreadable`` reads as nobody-looked-yet, never red.
STATUS_BY_VERDICT: dict[str, str] = {
    "green": "success",
    "pending": "pending",
    "failed": "failed",
    CHECKS_UNREADABLE: "",
}

#: Blank means no pipeline has started, which a new merge request or a repository without CI reports.
IN_PROGRESS_STATUSES = IN_PROGRESS_CI | {""}

#: ``skipped``: every job of the pipeline was excluded by ``rules:``.
SETTLED_STATUSES = GREEN_STATUSES | {"skipped"}

MANUAL_ACTION_STATUSES = frozenset({"manual"})

MANUAL_ACTION_KIND = "my_pr.manual_action"
FAILED_KIND = "my_pr.failed"


def needs_attention(status: str) -> bool:
    """Every status that is not settled, waiting on a person or in progress is red, an unknown one included."""
    return status not in SETTLED_STATUSES | MANUAL_ACTION_STATUSES | IN_PROGRESS_STATUSES


def red_facts(reader: RedPipelineReader | None, *, url: str, head_sha: str) -> SignalPayload:
    if reader is None or not head_sha:
        return {}
    if RedMrFixAttempt.objects.filter(pr_url=url, head_sha=head_sha, kind=RedMrFixAttempt.Kind.CI_RED).exists():
        return {}
    facts = RedPipelineFacts.last_read(url=url, head_sha=head_sha) or reader.read(url=url, head_sha=head_sha)
    return {"ci_facts": facts.as_payload()}


def pipeline_signal(payload: SignalPayload, *, reader: RedPipelineReader | None) -> ScanSignal | None:
    """The signal *payload*'s ``status`` calls for; ``None`` when the pipeline leaves the merge request as it is."""
    status, iid, title = str(payload.get("status") or ""), payload.get("iid"), payload.get("title")
    if status in MANUAL_ACTION_STATUSES:
        return ScanSignal(
            kind=MANUAL_ACTION_KIND,
            summary=f"PR #{iid} pipeline waiting for a manual action: {title}",
            payload=payload,
        )
    if needs_attention(status):
        facts = red_facts(reader, url=str(payload.get("url") or ""), head_sha=str(payload.get("head_sha") or ""))
        return ScanSignal(
            kind=FAILED_KIND,
            summary=f"PR #{iid} pipeline {status or 'no-status'} (not green): {title}",
            payload={**payload, **facts},
        )
    return None
