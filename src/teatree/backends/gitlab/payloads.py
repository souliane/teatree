from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Self, TypedDict, cast
from urllib.parse import quote

from teatree.backends.types import dig


class GitLabUser(TypedDict, total=False):
    """Subset of the GitLab user payload that teatree reads."""

    username: str


class GitLabMergeRequestSummary(TypedDict, total=False):
    """Subset of the GitLab MR response read for the review/open-state lookup."""

    reviewers: list[GitLabUser]
    state: str
    author: GitLabUser


WORK_ITEM_STATUS_QUERY = """\
query($projectPath: ID!, $iid: String!) {
    project(fullPath: $projectPath) {
        workItems(iids: [$iid]) {
            nodes {
                widgets {
                    type
                    ... on WorkItemWidgetStatus {
                        status { name }
                    }
                }
            }
        }
    }
}
"""

WORK_ITEM_ID_QUERY = """\
query($projectPath: ID!, $iid: String!) {
    project(fullPath: $projectPath) {
        workItems(iids: [$iid]) {
            nodes { id }
        }
    }
}
"""

WORK_ITEM_TYPE_ID_QUERY = """\
query($projectPath: ID!) {
    workspace: namespace(fullPath: $projectPath) {
        workItemTypes {
            nodes { id name }
        }
    }
}
"""

WORK_ITEM_CONVERT_MUTATION = """\
mutation($id: WorkItemID!, $typeId: WorkItemsTypeID!) {
    workItemConvert(input: {id: $id, workItemTypeId: $typeId}) {
        workItem { id }
        errors
    }
}
"""

WORK_ITEM_SET_PARENT_MUTATION = """\
mutation($id: WorkItemID!, $parentId: WorkItemID!) {
    workItemUpdate(input: {id: $id, hierarchyWidget: {parentId: $parentId}}) {
        workItem { id }
        errors
    }
}
"""


@dataclass(frozen=True, slots=True)
class WorkItemRef:
    project_path: str
    iid: int
    global_id: str

    def mutation_endpoint(self, query: str, variables: Mapping[str, object], parent: "WorkItemRef | None") -> str:
        project = quote(self.project_path, safe="")
        endpoint = f"projects/{project}/issues/{self.iid}/graphql"
        if variables.get("id") != self.global_id:
            return "graphql"
        if query == WORK_ITEM_CONVERT_MUTATION:
            return endpoint
        if (
            query == WORK_ITEM_SET_PARENT_MUTATION
            and parent is not None
            and parent.project_path == self.project_path
            and variables.get("parentId") == parent.global_id
        ):
            return endpoint
        return "graphql"


def work_item_global_id(data: object) -> str | None:
    nodes = dig(data, "data", "project", "workItems", "nodes")
    if not isinstance(nodes, list) or not nodes:
        return None
    first_node = nodes[0]
    if not isinstance(first_node, Mapping):
        return None
    gid = cast("Mapping[str, object]", first_node).get("id")
    return gid if isinstance(gid, str) else None


def work_item_type_global_id(data: object, type_name: str) -> str | None:
    nodes = dig(data, "data", "workspace", "workItemTypes", "nodes")
    if not isinstance(nodes, list):
        return None
    wanted = type_name.casefold()
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        node_dict = cast("Mapping[str, object]", node)
        name = node_dict.get("name")
        gid = node_dict.get("id")
        if isinstance(name, str) and name.casefold() == wanted and isinstance(gid, str):
            return gid
    return None


def mutation_errors(data: object, mutation: str) -> list[str]:
    errors = dig(data, "data", mutation, "errors")
    if isinstance(errors, list):
        return [str(error) for error in errors]
    top_level = dig(data, "errors")
    if isinstance(top_level, list):
        return [str(_error_message(entry)) for entry in top_level]
    return []


def _error_message(entry: object) -> str:
    if isinstance(entry, Mapping):
        message = cast("Mapping[str, object]", entry).get("message")
        if isinstance(message, str):
            return message
    return str(entry)


def status_from_work_item_payload(data: object) -> str | None:
    """Extract the Status-widget name from a work-item GraphQL payload.

    Returns ``None`` for any missing/null hop. GraphQL returns ``null`` (not
    an empty object) for a project the token cannot see / that no longer
    exists, and likewise for an absent ``workItems`` — a chained
    ``.get(..., {})`` does NOT substitute the default when the key is
    present-but-null, so each hop must be isinstance-guarded or ``None.get``
    would crash the whole label sync.
    """
    nodes = dig(data, "data", "project", "workItems", "nodes")
    if not isinstance(nodes, list) or not nodes:
        return None
    first_node = nodes[0]
    if not isinstance(first_node, Mapping):
        return None
    widgets = cast("Mapping[str, object]", first_node).get("widgets", [])
    if not isinstance(widgets, list):
        return None
    for widget in widgets:
        if not isinstance(widget, Mapping):
            continue
        widget_dict = cast("Mapping[str, object]", widget)
        if widget_dict.get("type") == "STATUS":
            status = widget_dict.get("status")
            if isinstance(status, Mapping):
                return str(cast("Mapping[str, object]", status).get("name", ""))
    return None


@dataclass(frozen=True, slots=True)
class ProjectAudience:
    """Who a project's forge shows it to: its visibility, whether a group shares it, and every member, inherited too."""

    visibility: str
    group_shared: bool
    members: frozenset[str] = frozenset()
    from_cache: bool = False

    @classmethod
    def of(cls, project: object) -> Self:
        if not isinstance(project, Mapping) or not isinstance(groups := project.get("shared_with_groups"), list):
            msg = "the project's group shares could not be read"
            raise TypeError(msg)
        return cls(str(project.get("visibility") or ""), bool(groups))

    @property
    def private_to_members(self) -> bool:
        return self.visibility == "private" and not self.group_shared

    @property
    def seen_by_one_account(self) -> bool:
        return self.private_to_members and len(self.members) == 1

    def with_members(self, members: Sequence[Mapping[str, object]]) -> Self:
        names = [member.get("username") for member in members]
        readable = [name.casefold() for name in names if isinstance(name, str) and name]
        if len(readable) != len(names):
            msg = "a member of the project names no username"
            raise TypeError(msg)
        return replace(self, members=frozenset(readable))

    def shown_beyond(self, login: str) -> str:
        """Who else than *login*, a case-folded account, may see the project; empty when nobody."""
        if self.visibility != "private":
            return f"it is {self.visibility or 'of unread visibility'}"
        if self.group_shared:
            return "a group shares it"
        if others := sorted(self.members - {login}):
            return f"{', '.join(others)} can see it"
        return "" if self.members else "no member was read"
