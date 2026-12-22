from teatree.forge_writes.routes import ROUTE_ACTIONS, action_for
from teatree.utils.gitlab_project_path import canonical_project_path

OWNER_KINDS = frozenset({"approve", "unapprove", "merge"})
ALLOWED_KINDS = frozenset(ROUTE_ACTIONS) - OWNER_KINDS


def refusal(project: str, kind: str, *, forge: str = "gitlab", owner_write: bool = False, item_kind: str = "") -> str:
    if reason := action_for(kind, item_kind=item_kind).write_refusal(project, forge=forge):
        return reason
    if kind in OWNER_KINDS and not owner_write:
        path = canonical_project_path(project)
        return (
            f"{kind} is refused on {path or project}: an approval or a merge is the owner's, "
            "sent only by the forge writer's own approve and merge verbs"
        )
    return ""
