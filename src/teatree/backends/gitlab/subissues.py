"""GitLab sub-issue (work-item) hierarchy helpers — the create_sub_issue concern.

GitLab forbids an Issue→Issue parent link, so a child is created as a plain
issue, converted to its work-item type via ``workItemConvert``, then linked under
the parent via ``workItemUpdate``. These free functions hold that GraphQL
machinery AND the :func:`create_child` orchestration over them, so the host
class stays a thin delegate focused on the cross-host Protocol surface. The
client is injected (like the merge-RPC runner), and so is the plain-issue
``create_issue`` the first hop needs — that keeps the shared leak-scrubbed create
path on the host rather than forking a second one here.
"""

from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlparse

from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.payloads import (
    WORK_ITEM_CONVERT_MUTATION,
    WORK_ITEM_ID_QUERY,
    WORK_ITEM_SET_PARENT_MUTATION,
    WORK_ITEM_TYPE_ID_QUERY,
    WorkItemRef,
    mutation_errors,
    work_item_global_id,
    work_item_type_global_id,
)
from teatree.types import RawAPIDict
from teatree.utils.url_slug import GitLabIssuePath


@dataclass(frozen=True)
class ChildSpec:
    """What the caller wants the child work item to be."""

    parent_url: str
    title: str
    body: str
    labels: list[str] | None = None
    child_type: str = "Task"


@dataclass(frozen=True)
class SubContext:
    repo: str
    project_path: str
    parent: WorkItemRef
    type_gid: str


def work_item_ref(client: GitLabAPI, project_path: str, iid: int) -> WorkItemRef | None:
    data = client.graphql(WORK_ITEM_ID_QUERY, {"projectPath": project_path, "iid": str(iid)})
    global_id = work_item_global_id(data)
    return WorkItemRef(project_path, iid, global_id) if global_id else None


def work_item_type_gid(client: GitLabAPI, project_path: str, type_name: str) -> str | None:
    data = client.graphql(WORK_ITEM_TYPE_ID_QUERY, {"projectPath": project_path})
    return work_item_type_global_id(data, type_name)


def resolve_sub_context(client: GitLabAPI, parent_url: str, child_type: str) -> "SubContext | RawAPIDict":
    parts = GitLabIssuePath.parse(urlparse(parent_url).path)
    if parts is None:
        return {"error": f"Not a GitLab issue URL: {parent_url}"}
    path, iid = parts
    project = client.resolve_project(path)
    if project is None:
        return {"error": f"Could not resolve project: {path}"}
    parent = work_item_ref(client, project.path_with_namespace, int(iid))
    if parent is None:
        return {"error": f"Could not resolve parent work item: {parent_url}"}
    type_gid = work_item_type_gid(client, project.path_with_namespace, child_type)
    if type_gid is None:
        return {"error": f"Unknown work item type: {child_type}"}
    return SubContext(
        repo=path,
        project_path=project.path_with_namespace,
        parent=parent,
        type_gid=type_gid,
    )


def convert_and_link(client: GitLabAPI, child: WorkItemRef, context: SubContext, child_type: str) -> RawAPIDict | None:
    convert = client.graphql(
        WORK_ITEM_CONVERT_MUTATION,
        {"id": child.global_id, "typeId": context.type_gid},
        work_item=child,
    )
    convert_errors = mutation_errors(convert, "workItemConvert")
    if convert_errors:
        return {"error": f"Convert to {child_type} failed: {'; '.join(convert_errors)}"}
    linked = client.graphql(
        WORK_ITEM_SET_PARENT_MUTATION,
        {"id": child.global_id, "parentId": context.parent.global_id},
        work_item=child,
        parent=context.parent,
    )
    link_errors = mutation_errors(linked, "workItemUpdate")
    if link_errors:
        return {"error": f"Parent link failed: {'; '.join(link_errors)}"}
    return None


def create_child(client: GitLabAPI, create_issue: Callable[..., RawAPIDict], spec: ChildSpec) -> RawAPIDict:
    """Create the child work item *spec* describes, under its parent.

    Three hops, because GitLab forbids an Issue→Issue parent link: create a plain
    issue, convert it to the child type, then nest it. Any failed hop returns
    ``{"error": ...}`` and leaves the partially-created child as a non-linked
    issue — recoverable by hand, which is better than deleting a real issue.
    """
    context = resolve_sub_context(client, spec.parent_url, spec.child_type)
    if not isinstance(context, SubContext):
        return context

    created = create_issue(repo=context.repo, title=spec.title, body=spec.body, labels=spec.labels)
    if "error" in created:
        return created
    child_iid = created.get("iid")
    if not isinstance(child_iid, int):
        return {"error": f"Child issue creation returned no iid: {created}"}

    child = work_item_ref(client, context.project_path, child_iid)
    if child is None:
        return {"error": f"Could not resolve created child work item: {created.get('web_url')}"}

    return convert_and_link(client, child, context, spec.child_type) or created
