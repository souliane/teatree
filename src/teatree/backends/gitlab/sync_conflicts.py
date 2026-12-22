"""Surface the user's OWN open authored MRs that are in merge conflict.

The followup sweep already fetches the author's open MRs (to upsert tickets);
this reads each raw MR's conflict signals and translates the conflicted ones
into the overlay-agnostic :class:`~teatree.types.ConflictedMR` shape so
``sync_followup`` can surface them loudly. Detection / reporting only — never
an auto-resolve or auto-push. A conflicted MR re-conflicts as master
advances, so it must be re-checked every sweep rather than cached.

GitLab method/field names that mirror the literal ``/merge_requests``
endpoint keep their GitLab-native naming.
"""

from typing import SupportsInt, cast

from teatree.backends.gitlab.merge_rpc import conflict_state
from teatree.backends.gitlab.sync_prs import extract_repo_path
from teatree.core.backend_protocols import MergeConflictState
from teatree.types import ConflictedMR, RawAPIDict, SyncResult


def is_conflicted(raw: RawAPIDict) -> bool:
    return conflict_state(raw) is MergeConflictState.CONFLICTED


def collect_conflicted_mrs(raw_prs: list[RawAPIDict], result: SyncResult) -> None:
    """Append every conflicted open authored MR in *raw_prs* to *result*."""
    for raw in raw_prs:
        if not is_conflicted(raw):
            continue
        repo_path = extract_repo_path(raw)
        result.conflicted_mrs.append(
            ConflictedMR(
                iid=int(cast("SupportsInt", raw.get("iid", 0))),
                repo=repo_path.rsplit("/", maxsplit=1)[-1],
                web_url=str(raw.get("web_url", "")),
                title=str(raw.get("title", "")),
            ),
        )
