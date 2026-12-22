import logging
from dataclasses import replace
from typing import Protocol

import httpx

from teatree.backends.github.api import ReviewThread
from teatree.config.repos_row import RepoAction
from teatree.core.backend_protocols import BackendResolutionError
from teatree.forge_writes.request import WriteRequest, classify
from teatree.forge_writes.routes import GITHUB, GITLAB
from teatree.ops.models import GitLabProject
from teatree.utils.forge import GITLAB_API_URL
from teatree.utils.forge_repository import canonical_forge_repository
from teatree.utils.forge_write_request import classify_mutation
from teatree.utils.gitlab_project_path import canonical_project_path, read_project_path
from teatree.utils.graphql_document import GraphqlRefusalError
from teatree.utils.run import CommandFailedError

logger = logging.getLogger(__name__)


class ProjectReader(Protocol):
    token: str
    base_url: str

    def get_json(self, endpoint: str) -> object: ...


def with_project_path(
    request: WriteRequest, reader: ProjectReader, *, payload: object = None
) -> tuple[WriteRequest, str]:
    """The request with its project path confirmed by the forge, or the reason it cannot be."""
    if request.forge == GITHUB and request.kind == "graphql_mutation":
        path = _thread_project(payload, token=reader.token)
        refusal = (
            RepoAction.READ.refusal(path, forge=GITHUB)
            if path
            else "the review thread's repository could not be established"
        )
        return replace(request, project_path=path), refusal
    request = _bind_work_item(request)
    if request.forge != GITLAB or request.method == "GRAPHQL":
        return replace(request, project_path=canonical_forge_repository(request.project_path)), ""
    named = canonical_project_path(request.project_path)
    ref = str(request.project_id) if request.project_id is not None else named
    if not ref:
        return replace(request, project_path=""), ""
    path = _live_path(ref, reader)
    if not path:
        return replace(request, project_path=""), f"project {ref} could not be resolved to a path"
    if named and path != named:
        return replace(request, project_path=path), f"project {named} moved to {path}; use the confirmed path"
    return replace(request, project_path=path), ""


def _bind_work_item(request: WriteRequest) -> WriteRequest:
    if request.forge != GITLAB or request.kind != "graphql_mutation" or not request.endpoint.endswith("/graphql"):
        return request
    item = classify("PUT", request.endpoint.removesuffix("/graphql"))
    if item.kind != "issue_edit":
        return request
    return replace(item, method=request.method, kind=request.kind, endpoint="graphql")


def _live_path(ref: str, reader: ProjectReader) -> str:
    try:
        path = read_project_path(ref, reader.get_json)
    except (httpx.HTTPError, BackendResolutionError, ValueError):
        logger.warning("forge write: project %s did not resolve to a path", ref, exc_info=True)
        return ""
    if path and ref.isdecimal() and reader.base_url == GITLAB_API_URL:
        GitLabProject.objects.learn(int(ref), path)
    return path


def _thread_project(payload: object, *, token: str) -> str:
    try:
        thread = classify_mutation(GITHUB, payload).argument
        return canonical_forge_repository(ReviewThread.repository(thread, token=token)) if thread else ""
    except (CommandFailedError, GraphqlRefusalError):
        return ""
