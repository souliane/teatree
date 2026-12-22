"""A merge or pull request owed an unasked review, stored as the change its delivery reports, for review intake to mint.

One row per pass (the offer time joins its key), so a mint the intake refused is offered again on the next pass.
A request that cannot be stored is not offered, and the poll keeps its signals.
"""

from dataclasses import replace

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.intake.forge_payload import web_url_of
from teatree.core.models.incoming_event import IncomingEvent
from teatree.core.views._github_poll_payload import pull_request_payload
from teatree.core.views._github_record import github_ingestion_record
from teatree.core.views._gitlab_poll_payload import merge_request_payload
from teatree.core.views._gitlab_record import gitlab_ingestion_record
from teatree.core.views._webhook_persistence import IngestionRecord, ingest
from teatree.types import RawAPIDict
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url


def _gitlab_record(ref: PrRef, pr: RawAPIDict) -> IngestionRecord | None:
    project_id = pr.get("project_id")
    if type(project_id) is not int:
        return None
    project: RawAPIDict = {"id": project_id, "path_with_namespace": ref.slug}
    return gitlab_ingestion_record(
        merge_request_payload(project, pr, action="update"),
        delivery_id="",
        event_header="",
        origin=IncomingEvent.Origin.POLL,
        occurred_at=None,
    )


def _github_record(host: CodeHostBackend, ref: PrRef, pr: RawAPIDict) -> IngestionRecord | None:
    # The listing is a search result, which names no repository id; the change key needs it.
    repository = host.get_repo(repo=ref.slug)
    if type(repository.get("id")) is not int:
        return None
    return github_ingestion_record(
        event="pull_request",
        payload=pull_request_payload(repository, pr),
        delivery="",
        signer="",
        origin=IncomingEvent.Origin.POLL,
    )


def offered_to_intake(host: CodeHostBackend, pr: RawAPIDict, offered_at: str) -> bool:
    if (ref := pr_ref_from_url(web_url_of(pr))) is None:
        return False
    try:
        if ref.host_kind == "gitlab":
            record = _gitlab_record(ref, pr)
        elif ref.host_kind == "github":
            record = _github_record(host, ref, pr)
        else:
            record = None
    except ValueError:
        return False
    if record is None:
        return False
    ingest(replace(record, idempotency_key=f"{record.idempotency_key}:offered:{offered_at}"))
    return True
