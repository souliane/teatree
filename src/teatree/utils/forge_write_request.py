import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from urllib.parse import quote, unquote

from teatree.utils.forge_write_routes import GITHUB, GITLAB, GRAPHQL_MUTATIONS, GUARD_ROUTES
from teatree.utils.graphql_document import GraphqlRefusalError, single_mutation
from teatree.utils.repo_argument import has_dot_segment

_ITEM = r"(?P<collection>merge_requests|issues)/(?P<iid>\d+)"
_ITEM_KIND = {"merge_requests": "mr", "pulls": "mr", "issues": "issue"}
UNSAFE_PATH = "unsafe_path"
_ITEM_SCOPED = re.compile(rf"projects/(?P<project>[^/]+)/{_ITEM}(?:/|$)")
_NON_EDITS = frozenset(
    {
        "note",
        "note_edit",
        "note_delete",
        "discussion",
        "resolve",
        "draft_note",
        "publish_drafts",
        "approve",
        "unapprove",
        "merge",
        "review",
    }
)


@dataclass(frozen=True, slots=True)
class WrittenAs:
    identity_kind: str
    account: str
    rung: int | None
    fingerprint: str


UNIDENTIFIED = WrittenAs("", "", None, "")


@dataclass(frozen=True, slots=True)
class WriteRequest:
    method: str
    endpoint: str
    kind: str
    item_kind: str
    item_iid: int | None
    project_id: int | None
    project_path: str
    forge: str = GITLAB
    comment_author: bool = False
    issue_comment: bool = False

    @property
    def project_ref(self) -> str:
        if self.forge == GITHUB:
            return self.project_path
        return str(self.project_id) if self.project_id is not None else quote(self.project_path, safe="")

    @property
    def item_path(self) -> str:
        if self.forge == GITHUB:
            return f"{'pulls' if self.item_kind == 'mr' else 'issues'}/{self.item_iid}"
        return f"{'merge_requests' if self.item_kind == 'mr' else 'issues'}/{self.item_iid}"

    @property
    def item_endpoint(self) -> str:
        """Where the item is read; on GitHub every pull request is also read as the issue of its number."""
        if self.forge == GITHUB:
            return f"repos/{self.project_path}/issues/{self.item_iid}"
        return f"projects/{self.project_ref}/{self.item_path}"

    @property
    def edits_item(self) -> bool:
        return self.item_iid is not None and self.kind not in _NON_EDITS


def classify(method: str, endpoint: str, *, forge: str = GITLAB) -> WriteRequest:
    path = endpoint.split("?", 1)[0].lstrip("/")
    verb = method.upper()
    names_a_work_item = forge == GITLAB and _ITEM_SCOPED.fullmatch(path.removesuffix("/graphql")) is not None
    unbound_mutation = verb == "GRAPHQL" and endpoint.removeprefix("/") != "graphql" and not names_a_work_item
    if has_dot_segment(endpoint) or unbound_mutation:
        return WriteRequest(verb, path, UNSAFE_PATH, "", None, None, "", forge)
    if verb == "GRAPHQL":
        return WriteRequest(verb, path, "graphql_mutation", "", None, None, "", forge)
    for row in GUARD_ROUTES[forge]:
        match = row.pattern.fullmatch(path)
        if row.method == verb and match:
            return replace(_request(verb, path, row.kind, match, forge), comment_author=row.comment_author)
    if forge == GITHUB:
        return WriteRequest(verb, path, "other", "", None, *_project(re.match(r"repos/([^/]+/[^/]+)", path)), forge)
    if match := _ITEM_SCOPED.match(path):
        return _request(verb, path, "item_other", match, forge)
    return WriteRequest(verb, path, "other", "", None, *_project(re.match(r"projects/([^/]+)", path)))


@dataclass(frozen=True, slots=True)
class RoutedMutation:
    root: str
    argument: str


def classify_mutation(forge: str, payload: object) -> RoutedMutation:
    query = payload.get("query") if isinstance(payload, Mapping) else None
    root, arguments = single_mutation(query if isinstance(query, str) else "")
    field = GRAPHQL_MUTATIONS.get(forge, {}).get(root)
    if field is None:
        msg = f"{root} is not a routed mutation"
        raise GraphqlRefusalError(msg)
    variables = payload.get("variables") if isinstance(payload, Mapping) else None
    match arguments:
        case ("(", "input", ":", "{", argument, ":", "$", variable, "}", ")") if argument == field and isinstance(
            variables, Mapping
        ):
            bound = variables.get(variable)
        case _:
            bound = None
    return RoutedMutation(root, bound if isinstance(bound, str) else "")


def _request(verb: str, path: str, kind: str, match: re.Match[str], forge: str) -> WriteRequest:
    groups = match.groupdict()
    iid = groups.get("iid")
    return WriteRequest(
        verb,
        path,
        kind,
        _ITEM_KIND[groups["collection"]] if iid else "",
        int(iid) if iid else None,
        *_project(match),
        forge,
        issue_comment=groups.get("collection") == "issues" and iid is None and kind in {"note_edit", "note_delete"},
    )


def _project(match: re.Match[str] | None) -> tuple[int | None, str]:
    if match is None:
        return None, ""
    project = unquote(match[1])
    return (int(project), "") if project.isdigit() else (None, project)
