"""Joining a GitLab merge train: one shape for the bound merge and the forge writer that sends it as the operator."""

from teatree.core.pr_message import PrMessage
from teatree.types import RawAPIDict
from teatree.utils.repo_argument import train_car_endpoint


def merges_through_train(project: object) -> bool:
    return isinstance(project, dict) and project.get("merge_trains_enabled") is True


def train_join(project_path: str, iid: int, *, sha: str, squash: bool) -> tuple[str, RawAPIDict]:
    """The endpoint and payload that put the request on its train, landing *sha* once the train pipeline passes."""
    return train_car_endpoint(project_path, iid), {"sha": sha, "squash": squash, "auto_merge": True}


def live_merge_text(merge_request: object) -> str | None:
    """The merge text the request's live title and description give, ``None`` when they cannot be read."""
    if not isinstance(merge_request, dict):
        return None
    title, description = merge_request.get("title"), merge_request.get("description") or ""
    if not isinstance(title, str) or not isinstance(description, str):
        return None
    return PrMessage(title=title, body=description).as_text()


def scanned_text_is_live(merge_request: object, scanned: str) -> bool:
    return live_merge_text(merge_request) == scanned
