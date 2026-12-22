"""The webhook payload of a change a poller read from the GitLab REST API, so a poll and a delivery build one record."""

from teatree.types import RawAPIDict


def _project(project: RawAPIDict) -> RawAPIDict:
    return {"id": project.get("id"), "path_with_namespace": project.get("path_with_namespace")}


def _username(person: object) -> str:
    name = person.get("username") if isinstance(person, dict) else None
    return name if isinstance(name, str) else ""


def _labels(item: RawAPIDict) -> RawAPIDict:
    labels = item.get("labels")
    return (
        {"labels": [{"title": label} for label in labels if isinstance(label, str)]} if isinstance(labels, list) else {}
    )


def _merge_request_subject(merge_request: RawAPIDict) -> RawAPIDict:
    return {"iid": merge_request.get("iid"), "web_url": merge_request.get("web_url"), **_labels(merge_request)}


def merge_request_payload(
    project: RawAPIDict, merge_request: RawAPIDict, *, action: str, actor: str = ""
) -> RawAPIDict:
    return {
        **_labels(merge_request),
        "object_kind": "merge_request",
        "user": {"username": actor},
        "project": _project(project),
        "object_attributes": {
            "iid": merge_request.get("iid"),
            "action": action,
            "state": merge_request.get("state"),
            "title": merge_request.get("title"),
            "draft": merge_request.get("draft"),
            "updated_at": merge_request.get("updated_at"),
            "url": merge_request.get("web_url"),
            "source_branch": merge_request.get("source_branch"),
            "target_branch": merge_request.get("target_branch"),
            "last_commit": {"id": merge_request.get("sha")},
        },
    }


def issue_payload(project: RawAPIDict, issue: RawAPIDict, *, action: str, actor: str = "") -> RawAPIDict:
    return {
        **_labels(issue),
        "object_kind": "issue",
        "user": {"username": actor},
        "project": _project(project),
        "object_attributes": {
            "iid": issue.get("iid"),
            "action": action,
            "state": issue.get("state"),
            "title": issue.get("title"),
            "description": issue.get("description"),
            "updated_at": issue.get("updated_at"),
            "url": issue.get("web_url"),
        },
    }


def push_payload(project: RawAPIDict, *, ref: str, after: str) -> RawAPIDict:
    return {
        "object_kind": "push",
        "user": {"username": ""},
        "project": _project(project),
        "ref": ref,
        "after": after,
        "checkout_sha": after,
    }


def pipeline_payload(
    project: RawAPIDict,
    pipeline: RawAPIDict,
    *,
    merge_request: RawAPIDict | None,
    source_sha: str = "",
) -> RawAPIDict:
    payload: RawAPIDict = {
        "object_kind": "pipeline",
        "user": {"username": _username(pipeline.get("user"))},
        "project": _project(project),
        "object_attributes": {
            "id": pipeline.get("id"),
            "sha": pipeline.get("sha"),
            "status": pipeline.get("status"),
            "ref": pipeline.get("ref"),
            "updated_at": pipeline.get("updated_at"),
        },
    }
    if merge_request is not None:
        subject = _merge_request_subject(merge_request)
        if source_sha:
            subject["last_commit"] = {"id": source_sha}
        payload["merge_request"] = subject
    return payload


def job_payload(project: RawAPIDict, job: RawAPIDict) -> RawAPIDict:
    pipeline = job.get("pipeline")
    pipeline = pipeline if isinstance(pipeline, dict) else {}
    return {
        "object_kind": "build",
        "user": {"username": _username(job.get("user"))},
        "project": _project(project),
        "ref": job.get("ref"),
        "sha": pipeline.get("sha"),
        "pipeline_id": pipeline.get("id"),
        "build_id": job.get("id"),
        "build_name": job.get("name"),
        "build_status": job.get("status"),
        "build_finished_at": job.get("finished_at"),
    }


def note_payload(project: RawAPIDict, note: RawAPIDict, *, merge_request: RawAPIDict) -> RawAPIDict:
    return {
        "object_kind": "note",
        "user": {"username": _username(note.get("author"))},
        "project": _project(project),
        "object_attributes": {
            "id": note.get("id"),
            "action": "update" if note.get("updated_at") != note.get("created_at") else "create",
            "note": note.get("body"),
            "noteable_type": note.get("noteable_type"),
            "created_at": note.get("created_at"),
            "updated_at": note.get("updated_at"),
        },
        "merge_request": _merge_request_subject(merge_request),
    }
