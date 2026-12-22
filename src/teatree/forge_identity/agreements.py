import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime

from teatree.seam_default.registry import factory_registry_entry
from teatree.utils.gitlab_project_path import canonical_project_path

SETTING = "forge_identity_exceptions"
logger = logging.getLogger(__name__)
_ACTIONS = frozenset({"git_push", "mr_write", "hook_clone"})


@dataclass(frozen=True, slots=True)
class ExceptionRecord:
    repo: str
    actions: frozenset[str]
    until: date
    granted_by: str
    reason: str
    ref: str


def _parse(raw: object) -> ExceptionRecord:
    if not isinstance(raw, dict):
        raise TypeError
    repo = canonical_project_path(raw.get("repo", ""))
    actions = raw.get("actions")
    if not repo or not isinstance(actions, list) or not actions or not set(actions) <= _ACTIONS:
        raise ValueError
    if any(not isinstance(raw.get(key), str) or not raw[key].strip() for key in ("granted_by", "reason", "ref")):
        raise ValueError
    return ExceptionRecord(
        repo, frozenset(actions), date.fromisoformat(raw["until"]), raw["granted_by"], raw["reason"], raw["ref"]
    )


def exception_status() -> tuple[tuple[ExceptionRecord, ...], str]:
    raw = factory_registry_entry(SETTING).get(SETTING, [])
    if not isinstance(raw, list):
        raw = [None]
    try:
        records = tuple(_parse(member) for member in raw)
    except (ValueError, TypeError, KeyError, AttributeError):
        problem = f"{SETTING} is malformed; every user fallback is off"
        logger.exception(problem)
        return (), problem
    today = datetime.now(UTC).date()
    return tuple(record for record in records if today < record.until), ""


def active_exceptions() -> tuple[ExceptionRecord, ...]:
    return exception_status()[0]
