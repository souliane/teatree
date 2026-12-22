"""Who a forge user object names: its login, whether it is an automation account, and who may approve."""

import re
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from teatree.types import RawAPIDict

_BOT_LOGIN = re.compile(r"bot$|(?:^|[-_.])bot[-_.]")


def username(user: object) -> str:
    if isinstance(user, dict):
        user = cast("RawAPIDict", user).get("username")
    return user.strip() if isinstance(user, str) else ""


def is_bot_account(user: object) -> bool:
    # GitLab flags bots only where it returns the full user; every bot login here ends in "bot" or has it as a word.
    flagged = isinstance(user, dict) and cast("RawAPIDict", user).get("bot") is True
    return flagged or _BOT_LOGIN.search(username(user).casefold()) is not None


def listed_names(raw: "RawAPIDict", key: str) -> list[str]:
    listed = raw.get(key)
    return [name for name in listed if isinstance(name, str)] if isinstance(listed, list) else []


def _members(approvals: "RawAPIDict", key: str, member: str) -> list["RawAPIDict"]:
    entries = approvals.get(key)
    found = [entry.get(member) for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []
    return [item for item in found if isinstance(item, dict)]


def eligible_approvers(approvals: "RawAPIDict") -> list[str]:
    """The groups (``group <path>``) and logins GitLab lists as able to approve a merge request."""
    groups = [
        f"group {group['full_path']}"
        for group in _members(approvals, "approver_groups", "group")
        if group.get("full_path")
    ]
    people = [login for user in _members(approvals, "approvers", "user") if (login := username(user))]
    return [*groups, *people]
