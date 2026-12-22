"""The writer's merge record: a merge a person did by hand, checked against the forge, kept as one `recorded` row."""

import json
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from teatree.backends.gitlab.merge_rpc import merge_state_of
from teatree.forge_identity.introspect import api_get
from teatree.forge_writer.guard import WriteGuard
from teatree.forge_writer.identity_kind import PERSON_IDENTITY_KIND
from teatree.forge_writer.ledger import Caller
from teatree.forge_writer.owner_request import MergeRecordRequest
from teatree.forge_writer.owner_verbs import NO_IDENTITY, OwnerRefusedError
from teatree.forge_writer.transport import NoWriteTokenError
from teatree.forge_writer.user_fallback import UserFallbackStore
from teatree.types import RawAPIDict
from teatree.utils.gitlab_project_path import canonical_project_path

HAND_SESSION_ORIGIN = "hand_session"


@dataclass(frozen=True, slots=True)
class HandMergeRecords:
    pool: UserFallbackStore
    guard: WriteGuard
    api: str

    def record(self, request: MergeRecordRequest) -> bool:
        """Whether a new row was entered; the writer reads the forge itself and sends nothing to it."""
        path = canonical_project_path(request.project)
        if not path:
            msg = "not a canonical GitLab project path"
            raise OwnerRefusedError(msg)
        merge_request = self._read(path, request.iid)
        state = merge_state_of(merge_request)
        if not state.is_merged:
            msg = f"{path}!{request.iid} is not merged on the forge (it is {merge_request.get('state')})"
            raise OwnerRefusedError(msg)
        if not state.has_merge_commit(request.merged_sha):
            msg = f"{request.merged_sha[:8]} is not the sha the merge request merged at"
            raise OwnerRefusedError(msg)
        if not state.merged_by:
            msg = "the forge names no account that merged it, so the row would name nobody"
            raise OwnerRefusedError(msg)
        written_as = json.dumps(
            {
                "identity_kind": PERSON_IDENTITY_KIND,
                "account": state.merged_by,
                "recorded_by": request.recorded_by,
                "merged_sha": request.merged_sha,
            },
            sort_keys=True,
        )
        caller = Caller(
            request.run,
            head_sha=str(merge_request.get("sha") or "").lower() or None,
            stated_reason=f"recorded after the fact by {request.recorded_by}",
            origin=HAND_SESSION_ORIGIN,
        )
        return self.guard.record_after(
            project=path, item=f"merge_requests/{request.iid}", kind="merge", caller=caller, written_as=written_as
        )

    def _read(self, path: str, iid: int) -> RawAPIDict:
        try:
            grant = self.pool.grant()
        except NoWriteTokenError as exc:
            msg = f"{NO_IDENTITY}: {exc}"
            raise OwnerRefusedError(msg) from exc
        if not self.pool.path_for(path):
            msg = f"{NO_IDENTITY}: the owner pool does not list {path}"
            raise OwnerRefusedError(msg)
        try:
            body = api_get(f"projects/{quote(path, safe='')}/merge_requests/{iid}", grant.token, api=self.api).json()
        except (httpx.HTTPError, ValueError) as exc:
            msg = f"the merge request could not be read ({type(exc).__name__}), so nothing was recorded"
            raise OwnerRefusedError(msg) from exc
        if not isinstance(body, dict):
            msg = "the merge request could not be read (not an object), so nothing was recorded"
            raise OwnerRefusedError(msg)
        return body
