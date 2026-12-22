"""Read requested reviewers and assignees without treating unreadable data as empty."""


def review_request_logins(payload: object, *, reviewer_key: str, login_key: str) -> tuple[str, ...] | None:
    """Return both assignment lists' logins, or unknown for an incomplete response."""
    if not isinstance(payload, dict):
        return None
    logins: list[str] = []
    for key in (reviewer_key, "assignees"):
        entries = payload.get(key)
        if not isinstance(entries, list):
            return None
        for entry in entries:
            login = entry.get(login_key) if isinstance(entry, dict) else None
            if not isinstance(login, str) or not login:
                return None
            logins.append(login)
    return tuple(logins)
