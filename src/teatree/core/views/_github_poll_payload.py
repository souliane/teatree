"""The delivery a GitHub change would have made, built from what the REST API lists, so both make one record."""

from teatree.types import RawAPIDict

_STATE_ACTIONS = {"closed": "closed"}


def repository_part(repository: RawAPIDict) -> RawAPIDict:
    return {key: repository.get(key) for key in ("id", "full_name", "html_url")}


def _person(item: RawAPIDict) -> RawAPIDict:
    user = item.get("user")
    return {"login": user.get("login"), "type": user.get("type")} if isinstance(user, dict) else {}


def _opener(item: RawAPIDict, action: str) -> RawAPIDict:
    """The item's author acted only in opening it; any later change names no actor, so its trust is the lowest."""
    return _person(item) if action == "opened" else {}


def subject_action(item: RawAPIDict, *, changed: str) -> str:
    """The action a delivery of the item's latest change named, as far as the listing tells it."""
    if (state := item.get("state")) in _STATE_ACTIONS:
        return _STATE_ACTIONS[str(state)]
    return "opened" if item.get("created_at") == item.get("updated_at") else changed


def pull_request_payload(repository: RawAPIDict, pull: RawAPIDict) -> RawAPIDict:
    action = subject_action(pull, changed="edited")
    return {
        "action": action,
        "pull_request": {**pull, "merged": pull.get("merged_at") is not None},
        "repository": repository_part(repository),
        "sender": _opener(pull, action),
    }


def review_payload(repository: RawAPIDict, pull: RawAPIDict, review: RawAPIDict) -> RawAPIDict:
    # The REST API spells a review's state in capitals, a delivery in lower case.
    state = review.get("state")
    return {
        "action": "submitted",
        "review": {**review, "state": state.lower() if isinstance(state, str) else state},
        "pull_request": pull,
        "repository": repository_part(repository),
        "sender": _person(review),
    }


def check_suite_payload(repository: RawAPIDict, suite: RawAPIDict) -> RawAPIDict:
    return {"action": "completed", "check_suite": suite, "repository": repository_part(repository), "sender": {}}


def issue_payload(repository: RawAPIDict, issue: RawAPIDict) -> RawAPIDict:
    action = subject_action(issue, changed="edited")
    return {
        "action": action,
        "issue": issue,
        "repository": repository_part(repository),
        "sender": _opener(issue, action),
    }


def push_payload(repository: RawAPIDict, *, branch: str, commit: RawAPIDict) -> RawAPIDict:
    found = commit.get("commit")
    details: RawAPIDict = found if isinstance(found, dict) else {}
    committer = details.get("committer")
    sha = commit.get("sha")
    return {
        "ref": f"refs/heads/{branch}",
        "after": sha,
        "head_commit": {
            "id": sha,
            "message": details.get("message"),
            "timestamp": committer.get("date") if isinstance(committer, dict) else None,
        },
        "repository": repository_part(repository),
        "pusher": {},
    }
