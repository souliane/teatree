from dataclasses import dataclass
from typing import Literal, TypedDict, cast
from urllib.parse import urlencode

import httpx

from teatree.backends.gitlab import GitLabCodeHost
from teatree.backends.gitlab.merge_rpc import merge_state_of
from teatree.core import backend_factory
from teatree.core.backend_protocols import BackendResolutionError, PrMergeState
from teatree.forge_client.trusted_forge import UntrustedForgeHostError, trusted_forge_base
from teatree.utils.git import remote_url
from teatree.utils.git_remote import web_base_from_remote
from teatree.utils.pr_ref import PrRef
from teatree.utils.run import CommandFailedError
from teatree.utils.secrets import SecretStoreError
from teatree.utils.url_slug import pr_ref_from_url


class ForgeUser(TypedDict, total=False):
    username: str


class MergedRequest(TypedDict, total=False):
    iid: int
    state: str
    source_branch: str
    sha: str
    merge_commit_sha: str
    squash_commit_sha: str
    web_url: str
    merged_at: str
    merged_by: ForgeUser
    merge_user: ForgeUser


@dataclass(frozen=True, slots=True)
class MergedRead:
    """The forge's merge request of a branch in the state asked, or why the forge could not be asked."""

    row: MergedRequest | None = None
    failure: str = ""


def merge_state(row: MergedRequest) -> PrMergeState:
    """The merge a merged-request row reports, who merged it and when included."""
    return merge_state_of(dict(row))


def request_ref(row: MergedRequest) -> PrRef | None:
    """The request a row is, read from its own address (forge host, project, number); ``None`` when it names none."""
    return pr_ref_from_url(str(row.get("web_url") or ""))


def merged_request(repo: str, branch: str, *, state: str = "merged") -> MergedRequest | None:
    return read_merged_request(repo, branch, state=state).row


def read_merged_request(repo: str, branch: str, *, state: str = "merged") -> MergedRead:
    """The strict read: a forge that cannot answer says so, never reads as a branch with no such merge request."""
    try:
        trusted_forge_base(web_base_from_remote(remote_url(repo)))
        host = backend_factory.code_host_for_repo_from_overlay(repo)
        if not isinstance(host, GitLabCodeHost):
            return MergedRead(failure=f"the forge of {repo} is not one whose merge requests can be read")
        project = host.client.resolve_project_from_remote(repo)
        if project is None:
            return MergedRead(failure=f"the forge project of {repo} could not be resolved")
        query = urlencode({"state": state, "source_branch": branch, "per_page": 1})
        rows = host.client.get_json(f"projects/{project.project_id}/merge_requests?{query}")
    except (
        httpx.HTTPError,
        ValueError,
        OSError,
        BackendResolutionError,
        SecretStoreError,
        CommandFailedError,
        UntrustedForgeHostError,
    ) as exc:
        return MergedRead(failure=f"the merge requests of {branch} could not be read: {exc}")
    if not isinstance(rows, list):
        return MergedRead(failure=f"the forge answered no list of the merge requests of {branch}")
    if not rows or not isinstance(rows[0], dict):
        return MergedRead()
    row = rows[0]
    return MergedRead(
        cast("MergedRequest", row) if row.get("state") == state and row.get("source_branch") == branch else None
    )


def merged_branch_field(repo: str, branch: str, field: Literal["iid", "sha", "merge_commit_sha"]) -> str:
    row = merged_request(repo, branch)
    value = row.get(field) if row is not None else None
    if field == "iid":
        return str(value) if isinstance(value, int) and not isinstance(value, bool) and value > 0 else ""
    return value if isinstance(value, str) else ""
