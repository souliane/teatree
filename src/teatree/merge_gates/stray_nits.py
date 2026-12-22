"""The factory's nit threads still open on the owner's own merge request resolve with no code change.

The run fixes the factory's own nits before the push, so a nit thread an earlier build posted is settled, never
reworked: no fix round runs for it, and it holds neither the factory's thread check nor the forge's resolved-threads
rule, whether or not a colleague approved the head.
"""

import re
from typing import TYPE_CHECKING

from teatree.core.on_behalf_gate_recorded import OnBehalfPostBlockedError
from teatree.core.review.nit_lane import NitLaneError, resolve_fixed_nit_threads
from teatree.forge_client.gitlab_merge_request import notes, open_thread_ids
from teatree.loop.scanners.base import ScanSignal
from teatree.merge_gates.followup_signal import followup_signal
from teatree.visibility import marker_pattern

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend
    from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest
    from teatree.types import RawAPIDict

_NIT_POINT = re.compile(rf"<!-- {marker_pattern('nit-point')}:[0-9a-f]{{16}} -->")


def stray_nit_threads(discussions: "list[RawAPIDict]") -> tuple[str, ...]:
    """The open threads whose last word is a nit the factory posted: a reply after it is answered, never closed."""
    still_open = open_thread_ids(discussions)
    return tuple(
        thread
        for discussion in discussions
        if (thread := str(discussion.get("id"))) in still_open
        and (said := [note for note in notes([discussion]) if not note.get("system")])
        and _NIT_POINT.search(str(said[-1].get("body") or ""))
    )


def settle_stray_nits(merge_request: "GitLabMergeRequest", host: "CodeHostBackend") -> ScanSignal | None:
    """Resolve the factory's nit threads still open on *merge_request*; a refusal is reported, never reworked."""
    if not (threads := stray_nit_threads(merge_request.discussions())):
        return None
    try:
        resolve_fixed_nit_threads(host, merge_request.url, threads)
    except (NitLaneError, OnBehalfPostBlockedError) as exc:
        return followup_signal("nit_resolve_failed", merge_request.url, f"the factory's nit threads stay open: {exc}")
    return None
