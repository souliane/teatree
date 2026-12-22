"""The write record of a merge done by hand: asked of the forge writer, which alone holds the ledger."""

import httpx

from teatree.core.merge.errors import HandMergeRecordError
from teatree.forge_writer.relay import ForgeWriterRefusedError, ForgeWriterRelay, ForgeWriterUnavailableError
from teatree.ops.models import Operator
from teatree.types import AskerLevel
from teatree.utils.pr_ref import PrRef


def record_hand_merge(ref: PrRef, merged_sha: str, recorded_by: str) -> bool:
    """Whether the writer entered a new row; a refusal, an unknown person or no writer raises."""
    if ref.host_kind != "gitlab":
        msg = f"the forge writer records GitLab merges only, not {ref.host_kind}"
        raise HandMergeRecordError(msg)
    if Operator.objects.level_of(gitlab_handle=recorded_by) is AskerLevel.UNKNOWN:
        msg = f"--by {recorded_by!r} is not an active registered person"
        raise HandMergeRecordError(msg)
    relay = ForgeWriterRelay.for_venue()
    if relay is None:
        msg = "the forge writer socket is not configured on this venue, so no write record can be made"
        raise HandMergeRecordError(msg)
    try:
        return relay.record_hand_merge(project=ref.slug, iid=ref.pr_id, merged_sha=merged_sha, recorded_by=recorded_by)
    except (ForgeWriterRefusedError, ForgeWriterUnavailableError, httpx.HTTPError) as unwritten:
        raise HandMergeRecordError(str(unwritten)) from unwritten
