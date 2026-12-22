"""The one call this process handles: its event, its payload, and what several handlers read off the payload.

Every hook event is a fresh process, so ``hook_router.main`` stamps the call once and nothing carries over. The deny
path reads it here to count a refusal against the session without every gate passing its payload along.
"""

from pathlib import Path

CURRENT_EVENT: str = ""
CURRENT_DATA: dict = {}

#: The tools whose payload names one file to write.
FILE_PATH_TOOLS = {"Edit", "Write"}


def stamp_hook_context(event: str, data: dict) -> None:
    global CURRENT_EVENT, CURRENT_DATA
    CURRENT_EVENT, CURRENT_DATA = event, data


def current_hook_context() -> tuple[str, dict]:
    """The event and payload of this call; empty before the router stamped it."""
    return CURRENT_EVENT, CURRENT_DATA


def resolve_cwd_repo(data: dict) -> Path | None:
    """Resolve the harness-provided ``cwd`` to a directory, if any."""
    cwd = data.get("cwd", "")
    if not cwd:
        return None
    path = Path(cwd)
    return path if path.is_dir() else None
