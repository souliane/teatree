"""The one check a forge discussion id passes before it becomes part of an API path."""

import re
from urllib.parse import quote

_DISCUSSION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def discussion_id_refusal(discussion_id: str) -> str:
    """Why *discussion_id* cannot name a thread, empty when it can: letters, digits, ``_`` and ``-`` only."""
    if _DISCUSSION_ID.fullmatch(discussion_id):
        return ""
    return f"Refusing: {discussion_id!r} is not a discussion id (letters, digits, '_' and '-' only, at most 64)."


def discussion_path_segment(discussion_id: str) -> str:
    return quote(discussion_id, safe="")
