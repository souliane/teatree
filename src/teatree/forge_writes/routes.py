from typing import Final

from teatree.config.repos_row import RepoAction
from teatree.utils.forge_write_routes import (
    GITHUB,
    GITLAB,
    GRAPHQL_MUTATIONS,
    GUARD,
    GUARD_ROUTES,
    MERGE,
    ROUTES,
    UPLOAD,
    WRITER,
    WRITER_ROUTES,
    Compiled,
    Dialect,
    Lane,
    Route,
    compiled,
)

ROUTE_ACTIONS: Final = {
    "note": RepoAction.COMMENT,
    "note_edit": RepoAction.COMMENT,
    "note_delete": RepoAction.COMMENT,
    "discussion": RepoAction.COMMENT,
    "resolve": RepoAction.COMMENT,
    "draft_note": RepoAction.COMMENT,
    "publish_drafts": RepoAction.COMMENT,
    "upload": RepoAction.COMMENT,
    "graphql_mutation": RepoAction.COMMENT,
    "review": RepoAction.REVIEW,
    "mr_create": RepoAction.OPEN_MR,
    "mr_edit": RepoAction.OPEN_MR,
    "issue_create": RepoAction.WRITE_ISSUE,
    "issue_edit": RepoAction.WRITE_ISSUE,
    "label": RepoAction.WRITE_ISSUE,
    "label_add": RepoAction.WRITE_ISSUE,
    "label_remove": RepoAction.WRITE_ISSUE,
    "assignee_add": RepoAction.WRITE_ISSUE,
    "approve": RepoAction.APPROVE,
    "unapprove": RepoAction.APPROVE,
    "merge": RepoAction.MERGE,
    "auto_merge_cancel": RepoAction.MERGE,
}


def action_for(kind: str, *, item_kind: str = "") -> RepoAction:
    if kind == "graphql_mutation" and item_kind == "issue":
        return RepoAction.WRITE_ISSUE
    return ROUTE_ACTIONS.get(kind, RepoAction.WRITE_REPOSITORY)


__all__ = [
    "GITHUB",
    "GITLAB",
    "GRAPHQL_MUTATIONS",
    "GUARD",
    "GUARD_ROUTES",
    "MERGE",
    "ROUTES",
    "ROUTE_ACTIONS",
    "UPLOAD",
    "WRITER",
    "WRITER_ROUTES",
    "Compiled",
    "Dialect",
    "Lane",
    "Route",
    "action_for",
    "compiled",
]
