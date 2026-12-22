import logging

from teatree.core.overlays.repo_ownership import resolve_repo_fix_mode
from teatree.core.overlays.review import RepoFixMode

_log = logging.getLogger(__name__)

_BLOCKED_PHRASES: tuple[str, ...] = (
    "unable to test",
    "could not test",
    "couldn't test",
    "blocked",
    "dev verification pending",
    "verification pending",
    "not verified",
    "pending cred",
    "not automatable",
    "was unable to",
    "waiting for",
)


class BlockedTestPlanPostError(ValueError):
    pass


def _matching_phrase(body: str) -> str | None:
    lower = body.lower()
    return next((p for p in _BLOCKED_PHRASES if p in lower), None)


def check_blocked_body(body: str, issue_url: str) -> None:
    phrase = _matching_phrase(body)
    if phrase is None:
        return
    if resolve_repo_fix_mode(issue_url) is RepoFixMode.FIX:
        _log.warning(
            "Test plan body contains blocked phrase %r on a repository the agent fixes %s — proceeding.",
            phrase,
            issue_url,
        )
        return
    msg = f"Refusing post to {issue_url}: body contains blocked phrase {phrase!r}."
    raise BlockedTestPlanPostError(msg)
