"""The checks an obligation can wait on: each answers passed, failed or unknown, and unknown never passes."""

import datetime as dt
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from urllib.parse import quote

import httpx
from django.db import DatabaseError

from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.core.models import Loop
from teatree.forge_client.gitlab_mr_state import read_merge_request
from teatree.forge_client.trusted_forge import UntrustedForgeHostError, trusted_forge_base
from teatree.forge_credentials import ForgeTokenState, resolve_url_token
from teatree.generation import current_generation
from teatree.loop.scanners.self_update_ci import CiVerdict, ForgeMainCiStatus
from teatree.ticket_intake.intake_requester import LabelHistoryUnreadableError, read_issue
from teatree.types import RawAPIDict, ScannerError
from teatree.url_classify import repo_and_iid

type Args = Mapping[str, object]


class Outcome(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Verdict:
    outcome: Outcome
    observed: str


@dataclass(frozen=True, slots=True)
class Condition:
    check: Callable[[Args, dt.datetime], Verdict]
    required: tuple[str, ...]


class UnreadableError(Exception):
    pass


def _text(args: Args, key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        msg = f"the argument {key!r} is missing or is not text"
        raise UnreadableError(msg)
    return value.strip()


def _day(args: Args, key: str) -> dt.date:
    try:
        return dt.datetime.fromisoformat(_text(args, key)).date()
    except ValueError as exc:
        msg = f"the argument {key!r} is not a YYYY-MM-DD day"
        raise UnreadableError(msg) from exc


def _verdict(observed: str, *, passed: bool) -> Verdict:
    return Verdict(Outcome.PASSED if passed else Outcome.FAILED, observed)


def _merge_request(url: str) -> tuple[RawAPIDict, str, str]:
    parsed = repo_and_iid(url)
    resolution = resolve_url_token(url, credential="gitlab_token")
    if parsed is None or resolution.state is not ForgeTokenState.TOKEN:
        msg = f"{url} is not a merge request URL, or no read token reaches it"
        raise UnreadableError(msg)
    project, iid = parsed
    merge_request = read_merge_request(url, project=project, iid=str(iid), token=resolution.token)
    if not isinstance(merge_request.get("state"), str):
        msg = f"{url} answered without a merge request state"
        raise UnreadableError(msg)
    return merge_request, project, resolution.token


def commits_not_in(url: str, *, project: str, token: str, generation: str, merge_sha: str) -> list[str] | None:
    """The commits of *merge_sha* the *generation* lacks, or None when the forge did not answer."""
    try:
        base = trusted_forge_base(url)
        endpoint = f"projects/{quote(project, safe='')}/repository/compare?from={generation}&to={merge_sha}"
        answer = GitLabHTTPClient(token=token, base_url=base).get_json(endpoint)
    except (UntrustedForgeHostError, OSError, ValueError):
        return None
    commits = answer.get("commits") if isinstance(answer, dict) else None
    return (
        [str(commit.get("id", "")) for commit in commits if isinstance(commit, dict)]
        if isinstance(commits, list)
        else None
    )


def _date_reached(args: Args, now: dt.datetime) -> Verdict:
    day = _day(args, "date")
    return _verdict(f"today is {now.date().isoformat()}, the day is {day.isoformat()}", passed=now.date() >= day)


def _mr_merged(args: Args, _now: dt.datetime) -> Verdict:
    merge_request, _project, _token = _merge_request(_text(args, "url"))
    state = str(merge_request["state"])
    return _verdict(f"merge request {state}", passed=state == "merged")


def _merged_deployed_read_back(args: Args, _now: dt.datetime) -> Verdict:
    url = _text(args, "url")
    merge_request, project, token = _merge_request(url)
    if merge_request["state"] != "merged":
        return Verdict(Outcome.FAILED, f"merge request {merge_request['state']}")
    merge_sha = str(merge_request.get("merge_commit_sha") or merge_request.get("squash_commit_sha") or "")
    if not merge_sha:
        msg = f"{url} is merged but names no merge commit"
        raise UnreadableError(msg)
    if not (generation := current_generation()):
        msg = "this process runs no image generation, so no deployed commit can be named"
        raise UnreadableError(msg)
    missing = commits_not_in(url, project=project, token=token, generation=generation, merge_sha=merge_sha)
    if missing is None:
        msg = f"the forge could not compare {merge_sha[:12]} with generation {generation[:12]}"
        raise UnreadableError(msg)
    reachable = "is not in" if missing else "is in"
    return _verdict(f"{merge_sha[:12]} {reachable} generation {generation[:12]}", passed=not missing)


def _default_branch_green(args: Args, _now: dt.datetime) -> Verdict:
    ci = ForgeMainCiStatus().verdict(repo=Path(_text(args, "repo")))
    if ci in {CiVerdict.GREEN, CiVerdict.RED}:
        return _verdict(f"default branch CI {ci.value}", passed=ci is CiVerdict.GREEN)
    return Verdict(Outcome.UNKNOWN, f"default branch CI {ci.value}")


def _issue_closed(args: Args, _now: dt.datetime) -> Verdict:
    state = read_issue(_text(args, "url")).get("state")
    if not isinstance(state, str):
        msg = "the issue answered without a state"
        raise UnreadableError(msg)
    return _verdict(f"issue {state}", passed=state == "closed")


def _loop_ran_since(args: Args, now: dt.datetime) -> Verdict:
    """An executed pass counts even when it withholds the cadence update. Older rows carry only that update."""
    name, since = _text(args, "loop"), _day(args, "since")
    row = Loop.objects.filter(name=name).first()
    if row is None:
        msg = f"no loop named {name!r} is registered"
        raise UnreadableError(msg)
    last = row.last_attempt_at or row.last_run_at
    if last is None:
        return Verdict(Outcome.FAILED, f"{name} last ran never")
    if last > now:
        return Verdict(Outcome.UNKNOWN, f"{name} has a run timestamp after the observation time: {last.isoformat()}")
    return _verdict(f"{name} last ran {last.isoformat()}", passed=last.astimezone(now.tzinfo).date() >= since)


CONDITIONS: dict[str, Condition] = {
    "date_reached": Condition(_date_reached, ("date",)),
    "mr_merged": Condition(_mr_merged, ("url",)),
    "merged_deployed_read_back": Condition(_merged_deployed_read_back, ("url",)),
    "default_branch_green": Condition(_default_branch_green, ("repo",)),
    "issue_closed": Condition(_issue_closed, ("url",)),
    "loop_ran_since": Condition(_loop_ran_since, ("loop", "since")),
}


def refusal(name: str, args: Args) -> str:
    """Why *name* with *args* cannot be registered on an obligation, or an empty string when it can."""
    if (condition := CONDITIONS.get(name)) is None:
        return f"no condition named {name!r}: the registered ones are {', '.join(sorted(CONDITIONS))}"
    if missing := [key for key in condition.required if key not in args]:
        return f"{name} needs {', '.join(missing)}"
    return ""


def evaluate(name: str, args: Args, now: dt.datetime) -> Verdict:
    if (condition := CONDITIONS.get(name)) is None:
        return Verdict(Outcome.UNKNOWN, f"no condition named {name!r}")
    try:
        return condition.check(args, now)
    except (
        UnreadableError,
        ScannerError,
        LabelHistoryUnreadableError,
        DatabaseError,
        httpx.HTTPError,
        ValueError,
        OSError,
    ) as exc:
        return Verdict(Outcome.UNKNOWN, str(exc))
