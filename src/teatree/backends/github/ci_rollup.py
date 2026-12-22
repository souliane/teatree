"""One status word for a pull request's checks: a failure beats a pending check, which beats success."""

from teatree.core.merge.github_checks import passed_check

_ROLLUP_FAIL_CONCLUSIONS = frozenset(
    {"FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"}
)
_ROLLUP_FAIL_STATES = frozenset({"FAILURE", "ERROR"})
_ROLLUP_PENDING_STATES = frozenset({"PENDING", "EXPECTED"})


def rollup_state(rollup: object) -> str:
    """One status word for the checks: a failure beats a pending check beats success; no checks is ``""``."""
    if not isinstance(rollup, list) or not rollup:
        return ""
    states = {_check_state(entry) for entry in rollup}
    if "" in states:
        return ""
    if "failure" in states:
        return "failure"
    return "pending" if "pending" in states else "success"


def _check_state(entry: object) -> str:
    if not isinstance(entry, dict):
        return ""
    state, status, conclusion = (str(entry.get(key) or "").upper() for key in ("state", "status", "conclusion"))
    if conclusion in _ROLLUP_FAIL_CONCLUSIONS or state in _ROLLUP_FAIL_STATES:
        return "failure"
    if state in _ROLLUP_PENDING_STATES or status in {"QUEUED", "IN_PROGRESS", "REQUESTED", "WAITING", "PENDING"}:
        return "pending"
    if passed_check(entry):
        return "success"
    return ""
