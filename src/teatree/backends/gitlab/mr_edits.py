"""The merge request web URL shape, and the one write that edits a merge request's own fields."""

import re
from urllib.parse import urlparse

from teatree.backends.gitlab.api import GitLabAPI
from teatree.config.closed_projects import refuse_write
from teatree.types import RawAPIDict

MR_URL_RE = re.compile(r"^/(?P<path>.+?)/-/merge_requests/(?P<iid>\d+)/?$")


def edit_merge_request(client: GitLabAPI, pr_url: str, fields: RawAPIDict) -> RawAPIDict:
    """Write *fields* on the merge request at *pr_url*, or the uniform ``{"error": ...}`` shape."""
    match = MR_URL_RE.match(urlparse(pr_url).path)
    if match is None:
        return {"error": f"Not a GitLab merge request URL: {pr_url}"}
    project = client.resolve_project(match["path"])
    if project is None:
        return {"error": f"Could not resolve project: {match['path']}"}
    refuse_write(project.path_with_namespace)
    return client.put_json(f"projects/{project.project_id}/merge_requests/{match['iid']}", fields) or {}
