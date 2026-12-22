"""The checks a GitHub merge waits for: the required contexts of the base branch, read from two sources.

The effective-rules endpoint (rulesets and classic protection, readable with a fine-grained token's read access) and
the classic protection endpoint (needs administration access, so a 403 there only makes that source unreadable) are
unioned. A required context that has not reported is a pending entry, never an absent one. A branch that requires
none is judged on every check at the head, and a head where nothing reported is unreadable, never green. On a plan
without branch protection a source answers GitHub's plan restriction, which holds for the whole repository, so one
such answer is enough where neither can be read; the head's Actions runs then stand in for the required set. Anything
else that cannot be read is :data:`ROLLUP_QUERY_FAILED`, refused like a red check.
"""

from dataclasses import dataclass
from urllib.parse import quote

from teatree.backends.github.api import api_get, api_get_paginated
from teatree.backends.github.call_failure import is_not_found
from teatree.backends.github.pull_graphql import ROLLUP, commit_rollup, pull_request, rollup_of
from teatree.backends.types import dig
from teatree.core.backend_protocols import ROLLUP_QUERY_FAILED
from teatree.core.modelkit.ci_queue import SUITE_CREATED_AT
from teatree.types import RawAPIDict
from teatree.utils.run import CommandFailedError

#: GitHub's answer on a private repository whose plan has no branch protection.
PLAN_RESTRICTION = "upgrade to github pro"
#: A required context that has not reported at the head yet.
NOT_REPORTED = "EXPECTED"
_NO_PROTECTION = ("branch not protected", "required status checks not enabled")


@dataclass(frozen=True, slots=True)
class SourceRead:
    """One source's required contexts; ``None`` when it could not be read."""

    names: frozenset[str] | None
    plan_restricted: bool = False


def _rules(slug: str, base: str, *, token: str) -> tuple[list[RawAPIDict] | None, bool]:
    """The base branch's effective rules, or ``None`` and whether GitHub answered its plan restriction."""
    try:
        return api_get_paginated(f"repos/{slug}/rules/branches/{quote(base, safe='')}", token=token, strict=True), False
    except (CommandFailedError, ValueError) as exc:
        return None, isinstance(exc, CommandFailedError) and PLAN_RESTRICTION in exc.stderr.lower()


def _protection(slug: str, base: str, leaf: str, *, token: str) -> tuple[RawAPIDict | None, bool]:
    """One classic protection setting of the base branch; ``{}`` when none is set, ``None`` when unreadable."""
    try:
        setting = api_get(f"repos/{slug}/branches/{quote(base, safe='')}/protection/{leaf}", token=token)
    except CommandFailedError as exc:
        text = exc.stderr.lower()
        if is_not_found(exc) or any(phrase in text for phrase in _NO_PROTECTION):
            return {}, False
        return None, PLAN_RESTRICTION in text
    return (setting, False) if isinstance(setting, dict) else (None, False)


def _contexts(checks: object) -> set[str]:
    listed = checks if isinstance(checks, list) else []
    return {
        check["context"]
        for check in listed
        if isinstance(check, dict) and isinstance(check.get("context"), str) and check["context"]
    }


def rules_contexts(slug: str, base: str, *, token: str) -> SourceRead:
    rules, restricted = _rules(slug, base, token=token)
    if rules is None:
        return SourceRead(None, plan_restricted=restricted)
    return SourceRead(
        frozenset().union(
            *(
                _contexts(dig(rule, "parameters", "required_status_checks"))
                for rule in rules
                if rule.get("type") == "required_status_checks"
            )
        )
    )


def protection_contexts(slug: str, base: str, *, token: str) -> SourceRead:
    protection, restricted = _protection(slug, base, "required_status_checks", token=token)
    if protection is None:
        return SourceRead(None, plan_restricted=restricted)
    names = {name for name in protection.get("contexts") or [] if isinstance(name, str) and name}
    return SourceRead(frozenset(names | _contexts(protection.get("checks"))))


def required_reviews(slug: str, base: str, *, token: str) -> int | None:
    """How many approving reviews the base branch requires (rules and classic protection); ``None`` when unknown.

    A plan without branch protection requires none. A rule or setting whose count is not a whole number is unknown.
    """
    rules, rules_restricted = _rules(slug, base, token=token)
    protection, protection_restricted = _protection(slug, base, "required_pull_request_reviews", token=token)
    if rules is None and protection is None:
        return 0 if rules_restricted or protection_restricted else None
    counts = [
        dig(rule, "parameters", "required_approving_review_count")
        for rule in rules or []
        if rule.get("type") == "pull_request"
    ]
    if protection:
        counts.append(protection.get("required_approving_review_count"))
    if not all(type(count) is int and count >= 0 for count in counts):
        return None
    return max(counts, default=0)


def _entry_name(entry: RawAPIDict) -> str:
    return str(entry.get("context") or entry.get("name") or "")


def _actions_runs_rollup(slug: str, head: str, *, token: str) -> list[RawAPIDict]:
    """The head's workflow runs as rollup entries; none at all is unreadable (the runs may not have started)."""
    try:
        page = api_get(f"repos/{slug}/actions/runs?head_sha={head}&per_page=100", token=token)
    except CommandFailedError:
        return [ROLLUP_QUERY_FAILED]
    runs = page.get("workflow_runs") if isinstance(page, dict) else None
    if not isinstance(runs, list) or not runs or (isinstance(page, dict) and page.get("total_count", 0) > len(runs)):
        return [ROLLUP_QUERY_FAILED]
    return [
        {
            "__typename": "CheckRun",
            "name": str(run.get("name") or ""),
            "status": str(run.get("status") or "").upper(),
            "conclusion": str(run.get("conclusion") or "").upper(),
            "startedAt": run.get("run_started_at") or run.get("created_at"),
            SUITE_CREATED_AT: run.get("created_at"),
        }
        for run in runs
        if isinstance(run, dict)
    ]


def required_rollup(slug: str, pr_id: int, *, token: str) -> list[RawAPIDict]:
    """The head's checks scoped to the required contexts, a pending entry for each one not reported yet."""
    pull = pull_request(slug, pr_id, f"baseRefName headRefOid {ROLLUP}", token=token)
    base, head = (pull or {}).get("baseRefName"), (pull or {}).get("headRefOid")
    if not isinstance(base, str) or not base or not isinstance(head, str) or not head:
        return [ROLLUP_QUERY_FAILED]
    return _scoped(slug, base, head, None if pull is None else rollup_of(pull), token=token)


def required_commit_rollup(slug: str, branch: str, sha: str, *, token: str) -> list[RawAPIDict]:
    """The checks of commit *sha*, scoped to *branch*'s required contexts as a pull request head's are."""
    if not branch or not sha:
        return [ROLLUP_QUERY_FAILED]
    return _scoped(slug, branch, sha, commit_rollup(slug, sha, token=token), token=token)


def _scoped(slug: str, base: str, head: str, rollup: list[RawAPIDict] | None, *, token: str) -> list[RawAPIDict]:
    sources = (rules_contexts(slug, base, token=token), protection_contexts(slug, base, token=token))
    readable = [source.names for source in sources if source.names is not None]
    if not readable:
        if any(source.plan_restricted for source in sources):
            return _actions_runs_rollup(slug, head, token=token)
        return [ROLLUP_QUERY_FAILED]
    if rollup is None:
        return [ROLLUP_QUERY_FAILED]
    required = frozenset().union(*readable)
    if not required:
        return rollup or [ROLLUP_QUERY_FAILED]
    reported = [entry for entry in rollup if _entry_name(entry) in required]
    missing = required - {_entry_name(entry) for entry in reported}
    return reported + [
        {"__typename": "StatusContext", "context": name, "state": NOT_REPORTED} for name in sorted(missing)
    ]


__all__ = [
    "NOT_REPORTED",
    "PLAN_RESTRICTION",
    "SourceRead",
    "protection_contexts",
    "required_commit_rollup",
    "required_reviews",
    "required_rollup",
    "rules_contexts",
]
