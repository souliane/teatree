"""The verdict over a GitHub pull request's required checks, as the backend scoped them.

The backend returns only the required contexts (a missing one as a pending entry), so every entry counts. The newest
entry per name wins: a failed run superseded by a newer success for the same name does not block, as on GitHub.
"""

from teatree.types import RawAPIDict

_GREEN_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_GREEN_STATES = frozenset({"SUCCESS"})
_RED_STATES = frozenset({"FAILURE", "ERROR"})


def _name(entry: RawAPIDict) -> str:
    return str(entry.get("context") or entry.get("name") or "")


def passed_check(entry: RawAPIDict) -> bool:
    if entry.get("__typename") == "StatusContext":
        return str(entry.get("state") or "").upper() in _GREEN_STATES
    return (
        str(entry.get("status") or "").upper() == "COMPLETED"
        and str(entry.get("conclusion") or "").upper() in _GREEN_CONCLUSIONS
    )


def _entry_verdict(entry: RawAPIDict) -> str:
    if passed_check(entry):
        return "green"
    if entry.get("__typename") == "StatusContext":
        return "failed" if str(entry.get("state") or "").upper() in _RED_STATES else "pending"
    return "failed" if str(entry.get("status") or "").upper() == "COMPLETED" else "pending"


def newest_per_name(rollup: list[RawAPIDict]) -> dict[str, RawAPIDict]:
    newest: dict[str, RawAPIDict] = {}
    for entry in rollup:
        name = _name(entry)
        if name not in newest or str(entry.get("startedAt") or "") >= str(newest[name].get("startedAt") or ""):
            newest[name] = entry
    return newest


def github_checks_verdict(rollup: list[RawAPIDict]) -> str:
    """``green`` when every check passed, ``failed`` on any red, else ``pending``; nothing reported is never green."""
    verdicts = {_entry_verdict(entry) for entry in newest_per_name(rollup).values()}
    if "failed" in verdicts:
        return "failed"
    return "pending" if "pending" in verdicts or not verdicts else "green"


def github_failing_checks(rollup: list[RawAPIDict]) -> frozenset[str]:
    """The required checks whose newest run failed: what a red verdict names."""
    return frozenset(name for name, entry in newest_per_name(rollup).items() if _entry_verdict(entry) == "failed")


__all__ = ["github_checks_verdict", "github_failing_checks", "newest_per_name", "passed_check"]
