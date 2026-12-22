"""What a GitLab payload names: a text field at a path, and the merge request its event is about."""

from dataclasses import dataclass

from teatree.types import RawAPIDict


def payload_text(payload: RawAPIDict, *path: str) -> str:
    value: object = payload
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return str(value or "")


@dataclass(frozen=True, slots=True)
class GitLabMergeRequestRef:
    project: str
    iid: int
    head_sha: str


def merge_request_ref(payload: RawAPIDict) -> GitLabMergeRequestRef | None:
    """The merge request a GitLab event is about: the MR itself, or the one its note or pipeline names."""
    kind = payload.get("object_kind")
    subject = payload.get("object_attributes") if kind == "merge_request" else payload.get("merge_request")
    project = payload_text(payload, "project", "path_with_namespace")
    if not isinstance(subject, dict) or type(iid := subject.get("iid")) is not int or not project:
        return None
    pipeline_sha = payload_text(payload, "object_attributes", "sha") if kind == "pipeline" else ""
    return GitLabMergeRequestRef(project, iid, payload_text(subject, "last_commit", "id") or pipeline_sha)


def merge_request_url(payload: RawAPIDict) -> str:
    """The web URL a merge request event carries for its subject; empty for any other event."""
    return payload_text(payload, "object_attributes", "url") if payload.get("object_kind") == "merge_request" else ""
