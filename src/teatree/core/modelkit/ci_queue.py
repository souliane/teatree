"""How long the CI of a merge request head has waited for its first job, read from what its listing already holds.

GitLab's head pipeline waits while its status says no job runs yet, since it was created. GitHub's checks wait while
every check run is still queued, since their check suite was created. A wait past :data:`SATURATED_AFTER` means the
runners are busy.
"""

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Final

SATURATED_AFTER: Final = timedelta(minutes=20)
#: The key of a GitHub listing's checks summary that holds when its queued checks were created.
QUEUED_SINCE: Final = "queued_since"
#: The key of a GitHub check entry that holds when its check suite was created.
SUITE_CREATED_AT: Final = "suiteCreatedAt"
_GITLAB_NOT_STARTED = frozenset({"created", "preparing", "pending"})
_GITHUB_QUEUED = frozenset({"QUEUED", "REQUESTED"})


def forge_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def github_queued_since(checks: Iterable[object]) -> str | None:
    """When the head's check suites were created, while every check run is still queued."""
    runs = [entry for entry in checks if isinstance(entry, Mapping) and entry.get("__typename") == "CheckRun"]
    if not runs or any(str(run.get("status") or "").upper() not in _GITHUB_QUEUED for run in runs):
        return None
    created = [moment for run in runs if (moment := forge_time(run.get(SUITE_CREATED_AT))) is not None]
    return min(created).isoformat() if created else None


def queued_since(pr: Mapping[str, object]) -> datetime | None:
    """Since when a listed merge request's head CI has waited for its first job; ``None`` once one runs."""
    pipeline = pr.get("head_pipeline")
    if isinstance(pipeline, Mapping):
        if str(pipeline.get("status") or "").lower() not in _GITLAB_NOT_STARTED:
            return None
        return forge_time(pipeline.get("created_at"))
    checks = pr.get("status_check_rollup")
    return forge_time(checks.get(QUEUED_SINCE)) if isinstance(checks, Mapping) else None


__all__ = ["QUEUED_SINCE", "SATURATED_AFTER", "SUITE_CREATED_AT", "forge_time", "github_queued_since", "queued_since"]
