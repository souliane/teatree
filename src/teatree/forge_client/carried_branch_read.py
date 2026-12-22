"""The forge's word on a branch outside the namespace: the open merge request it is the source of, in its project."""

from collections.abc import Mapping
from urllib.parse import quote

import httpx
from django.core.exceptions import ImproperlyConfigured

from teatree.backends.gitlab import GitLabCodeHost
from teatree.backends.gitlab.forge_users import username
from teatree.backends.gitlab.http_client import GitLabHTTPClient, ProjectInfo
from teatree.core import backend_factory
from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.self_forge_identities import ExternalIssueRefusedError, require_self_authored_pr
from teatree.forge_client.trusted_forge import UntrustedForgeHostError, trusted_forge_base
from teatree.utils.git_remote import host_from_remote, slug_from_remote, web_base_from_remote
from teatree.utils.gitlab_project_path import canonical_project_path
from teatree.utils.run import CommandFailedError
from teatree.utils.secrets import SecretStoreError
from teatree.utils.url_slug import pr_ref_from_url

_UNREAD = (
    UntrustedForgeHostError,
    httpx.HTTPError,
    ValueError,
    TypeError,
    KeyError,
    OSError,
    ImproperlyConfigured,
    BackendResolutionError,
    SecretStoreError,
    CommandFailedError,
)


class CarriedBranchUnreadError(Exception):
    def __init__(self, branch: str, cause: object) -> None:
        super().__init__(f"the forge could not confirm the merge request of {branch}: {cause}")


def carried_refusal(repo: str, *, address: str, branch: str, request_url: str) -> str:
    """A reason only for a missing request or branch in its confirmed project. Every other hold raises."""
    try:
        confirmed = _confirmed(repo, address=address, branch=branch, request_url=request_url)
    except ExternalIssueRefusedError as exc:
        reason = (
            f"its merge request was written by {exc.author}, neither the owner nor one of our bots"
            if exc.author
            else str(exc)
        )
        raise CarriedBranchUnreadError(branch, reason) from exc
    except _UNREAD as exc:
        raise CarriedBranchUnreadError(branch, exc) from exc
    return "" if confirmed else f"the forge answered no merge request or no branch for {branch}"


def _confirmed(repo: str, *, address: str, branch: str, request_url: str) -> bool:
    if (host := backend_factory.code_host_for_repo_from_overlay(repo)) is None:
        raise CarriedBranchUnreadError(branch, f"no forge client is configured for {repo}")
    if not isinstance(host, GitLabCodeHost):
        raise CarriedBranchUnreadError(branch, f"the forge of {repo} is not one whose merge requests can be read")
    if not (read := host_from_remote(host.client.base_url)):
        raise CarriedBranchUnreadError(branch, f"the forge client's address {host.client.base_url} names no host")
    trusted_forge_base(web_base_from_remote(address))
    if read != host_from_remote(address):
        raise CarriedBranchUnreadError(branch, f"the forge client reads {read}, not the host {branch} is pushed to")
    if (request := pr_ref_from_url(request_url)) is None:
        raise CarriedBranchUnreadError(branch, f"{request_url} is not the address of a merge request")
    # GitLab answers 404 for a project the reading account lost, which a later round can read again.
    if (project := host.client.resolve_project(request.slug)) is None:
        raise CarriedBranchUnreadError(branch, f"the forge shows no project for {request_url}")
    pushed = canonical_project_path(slug_from_remote(address))
    if not pushed or pushed != canonical_project_path(project.path_with_namespace):
        raise CarriedBranchUnreadError(
            branch, f"its merge request is of {project.path_with_namespace}, not the project {branch} is pushed to"
        )
    merge_request = _carried_request(host.client, project=project, iid=request.pr_id, branch=branch)
    if merge_request is None:
        return False
    # An account the forge cannot name narrows who counts as us, so the owner's request would read as someone else's.
    if not host.current_user():
        raise CarriedBranchUnreadError(branch, "the forge did not name the account that reads it")
    author = merge_request.get("author")
    require_self_authored_pr(
        host=host, pr_url=request_url, observed_author=username(author) if isinstance(author, dict) else ""
    )
    return True


def _carried_request(
    client: GitLabHTTPClient, *, project: ProjectInfo, iid: int, branch: str
) -> Mapping[str, object] | None:
    endpoint = f"projects/{project.project_id}"
    merge_request = _found(
        client,
        f"{endpoint}/merge_requests/{iid}",
        {"iid": int, "state": str, "source_branch": str, "source_project_id": int, "target_project_id": int},
    )
    listed = _found(
        client,
        f"{endpoint}/repository/branches/{quote(branch, safe='')}",
        {"name": str, "default": bool, "protected": bool},
    )
    if merge_request is not None and merge_request["iid"] != iid:
        raise CarriedBranchUnreadError(branch, f"merge_requests returned another iid for {iid}")
    if listed is not None and listed["name"] != branch:
        raise CarriedBranchUnreadError(branch, "repository/branches returned another branch name")
    if merge_request is None or listed is None:
        return None
    if refusal := _unconfirmed(merge_request, listed, project=project, branch=branch):
        raise CarriedBranchUnreadError(branch, refusal)
    return merge_request


def _found(client: GitLabHTTPClient, endpoint: str, fields: Mapping[str, type]) -> Mapping[str, object] | None:
    try:
        payload = client.get_json(endpoint)
    except httpx.HTTPStatusError as missing:
        if missing.response.status_code == httpx.codes.NOT_FOUND:
            return None
        raise
    if not isinstance(payload, dict):
        msg = f"{endpoint} did not return an object"
        raise TypeError(msg)
    for name, kind in fields.items():
        value = payload.get(name)
        if type(value) is not kind or (isinstance(value, str) and not value.strip()):
            msg = f"{endpoint} returned an unreadable {name}"
            raise ValueError(msg)
    return payload


def _unconfirmed(
    merge_request: Mapping[str, object], listed: Mapping[str, object], *, project: ProjectInfo, branch: str
) -> str:
    if merge_request.get("state") != "opened":
        return f"its merge request is {merge_request.get('state')} on the forge"
    if merge_request.get("source_branch") != branch:
        return f"its merge request comes from {merge_request.get('source_branch')}, not {branch}"
    if not merge_request.get("source_project_id") == merge_request.get("target_project_id") == project.project_id:
        return f"its merge request does not come from {project.path_with_namespace} itself"
    if branch == project.default_branch or listed.get("default") is not False:
        return f"{branch} is the default branch of {project.path_with_namespace}"
    if listed.get("protected") is not False:
        return f"{branch} is a protected branch of {project.path_with_namespace}"
    return ""
