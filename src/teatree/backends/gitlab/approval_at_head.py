"""Whether a GitLab merge request is approved at its current head: an approval given after the last push to it.

GitLab may keep an approval across a push, so ``approvals_left == 0`` alone does not say the newest code was
approved. Each approval is dated by GitLab's ``approved_at``, else by that approver's latest approval system note,
and counts only when it is not older than the push of the head the merge request now shows.
"""

import datetime as dt
import time
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass, replace
from typing import cast
from urllib.parse import quote, urlsplit

import httpx

from teatree.backends.gitlab.forge_users import is_bot_account, username
from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.backends.gitlab.merge_request_reads import all_notes, all_threads, merge_request_object
from teatree.backends.gitlab.overlay_api import MissingGitLabTokenError, gitlab_api_for
from teatree.core.backend_protocols import ApprovalState, approval_granted
from teatree.core.publishing.forge_head import (
    ForgeHead,
    ForgeHeadUnreadableError,
    HeadVote,
    independent_approvers,
    independent_votes,
)
from teatree.core.review.nag_owed import APPROVAL_NOTE
from teatree.core.self_forge_identities import declared_identities_for_url, self_identity_set
from teatree.forge_credentials import resolve_url_token
from teatree.types import RawAPIDict
from teatree.url_classify import Forge, forge_of, repo_and_iid

#: One placement asks the judge up to three times (scanner, egress, wire); the head is re-read every time and
#: only the approval answer at that same head is reused for a minute.
_FRESH_SECONDS = 60.0
_answers: dict[tuple[str, str, str], tuple[float, ForgeHead]] = {}


def head_pushed_at(versions: Iterable[RawAPIDict], head: str) -> dt.datetime | None:
    pushed = [
        dt.datetime.fromisoformat(str(version["created_at"]))
        for version in versions
        if version.get("head_commit_sha") == head and version.get("created_at")
    ]
    return max(pushed) if pushed else None


def dated_approvals(approvals: RawAPIDict, notes: Iterable[RawAPIDict]) -> Iterator[tuple[object, dt.datetime | None]]:
    noted: dict[str, dt.datetime] = {}
    for note in notes:
        if note.get("system") and str(note.get("body") or "").strip() == APPROVAL_NOTE and note.get("created_at"):
            name = username(note.get("author")).casefold()
            at = dt.datetime.fromisoformat(str(note["created_at"]))
            noted[name] = max(at, noted.get(name, at))
    entries = approvals.get("approved_by")
    for entry in entries if isinstance(entries, list) else ():
        record = cast("RawAPIDict", entry) if isinstance(entry, dict) else {}
        user = record.get("user")
        name = username(user)
        given = record.get("approved_at")
        if isinstance(given, str):
            yield user, dt.datetime.fromisoformat(given)
        else:
            yield user, noted.get(name.casefold()) if name else None


class UndatedApprovalError(ValueError):
    """An approval that could count at the head carries no date, so whether it covers the head is unknown."""


def _current_logins(votes: Iterable[HeadVote], *, require_dates: bool) -> set[str]:
    votes = tuple(votes)
    current = {vote.login for vote in votes if vote.login and vote.current}
    if require_dates and not current and any(vote.current is None for vote in votes):
        msg = "the forge did not date an approval that could count at this head"
        raise UndatedApprovalError(msg)
    return current


def approvers_at(
    approvals: RawAPIDict,
    *,
    since: dt.datetime,
    notes: Iterable[RawAPIDict],
    counted: Collection[str] | None = None,
) -> set[str]:
    votes = _votes_at(approvals, since, notes)
    counting = votes if counted is None else (vote for vote in votes if vote.login in counted)
    return _current_logins(counting, require_dates=counted is not None)


def _votes_at(approvals: RawAPIDict, pushed: dt.datetime | None, notes: Iterable[RawAPIDict]) -> tuple[HeadVote, ...]:
    return tuple(
        HeadVote(
            username(user).casefold(),
            at >= pushed if at is not None and pushed is not None else None,
            is_bot_account(user),
        )
        for user, at in dated_approvals(approvals, notes)
    )


@dataclass(frozen=True, slots=True)
class Approvals:
    """A merge request's approvals and approval notes, and who wrote it."""

    approvals: RawAPIDict
    notes: Iterable[RawAPIDict]
    author: str

    @staticmethod
    def rule_state(payload: RawAPIDict) -> ApprovalState | None:
        left, entries = payload.get("approvals_left"), payload.get("approved_by")
        if type(left) is not int or left < 0 or not isinstance(entries, list):
            return None
        names = [name for entry in entries if isinstance(entry, dict) and (name := username(entry.get("user")))]
        if len(names) != len(entries):
            return None
        return ApprovalState(approvals_left=left, approved_by=names, unresolved_resolvable=0)

    def independent_since(
        self,
        pushed: dt.datetime,
        *,
        factory_logins: Iterable[str],
        excluded_logins: Collection[str] = (),
        require_dates: bool = False,
    ) -> set[str]:
        """People other than the author who approved since *pushed*; a factory login counts only on another's work."""
        votes = _votes_at(self.approvals, pushed, self.notes)
        independent = independent_votes(votes, self.author, factory_logins, excluded=excluded_logins)
        return _current_logins(independent, require_dates=require_dates)


def _granted(approvals: RawAPIDict) -> bool:
    """The one approval threshold on GitLab's raw answer; a missing or mistyped field reads as not approved."""
    state = Approvals.rule_state(approvals)
    return state is not None and approval_granted(state)


def read_forge_head(
    api: GitLabHTTPClient, project: str, iid: int, *, factory_logins: Iterable[str], own_logins: set[str]
) -> ForgeHead:
    return _HeadReader(api, factory_logins, own_logins).read(project, iid)


@dataclass(frozen=True, slots=True)
class _HeadReader:
    api: GitLabHTTPClient
    factory_logins: Iterable[str]
    own_logins: set[str]

    def read(self, project: str, iid: int, *, fresh: bool = False) -> ForgeHead:
        base = f"projects/{quote(project, safe='')}/merge_requests/{iid}"
        detail = merge_request_object(self.api, base)
        head = str(detail.get("sha") or "")
        if not head:
            msg = f"{project}!{iid} names no head commit"
            raise ForgeHeadUnreadableError(msg)
        merged, closed = detail.get("state") == "merged", detail.get("state") == "closed"
        key = self.api.base_url, base, head
        if not fresh and (cached := _answers.get(key)) is not None and time.monotonic() - cached[0] < _FRESH_SECONDS:
            return replace(cached[1], merged=merged, closed=closed)
        pushed = head_pushed_at(self.api.get_json_paginated(f"{base}/versions?per_page=100"), head)
        notes = all_notes(self.api, base)
        approvals = Approvals(
            merge_request_object(self.api, f"{base}/approvals"), notes or [], author=username(detail.get("author"))
        )
        granted = _granted(approvals.approvals)
        if granted and pushed is None:
            msg = f"no push of the head {head[:8]} of {project}!{iid} is listed"
            raise ForgeHeadUnreadableError(msg)
        votes = _votes_at(approvals.approvals, pushed, approvals.notes)
        answer = ForgeHead(
            head,
            votes=votes,
            approved_at_head=granted and bool(independent_approvers(votes, approvals.author, self.factory_logins)),
            merged=merged,
            closed=closed,
            own_approval_at_head=any(vote.current and vote.login in self.own_logins for vote in votes),
            threads=all_threads(self.api, base, self.own_logins),
        )
        _answers[key] = (time.monotonic(), answer)
        return answer


def forge_head_for_url(url: str, *, fresh: bool = False, base_url: str = "") -> ForgeHead:
    """The reader the backends app installs for the reaction judge: GitLab merge requests, under the URL's token."""
    parsed = repo_and_iid(url)
    if forge_of(url) is not Forge.GITLAB or parsed is None:
        msg = f"{url} is not a GitLab merge request"
        raise ForgeHeadUnreadableError(msg)
    resolution = resolve_url_token(url, credential="gitlab_token")
    try:
        api = gitlab_api_for(resolution, base_url=base_url)
        configured, target = urlsplit(api.base_url), urlsplit(url)
        if not target.hostname or (target.scheme, target.netloc.casefold()) != (
            configured.scheme,
            configured.netloc.casefold(),
        ):
            msg = f"{url} is outside the configured GitLab host"
            raise ForgeHeadUnreadableError(msg)
        reader = _HeadReader(api, declared_identities_for_url(url), self_identity_set(url))
        return reader.read(*parsed, fresh=fresh)
    except MissingGitLabTokenError as missing:
        msg = f"{resolution.setting} is {resolution.state.value}"
        raise ForgeHeadUnreadableError(msg) from missing
    except (httpx.HTTPError, ValueError) as failed:
        raise ForgeHeadUnreadableError(str(failed)) from failed


def forget_forge_heads() -> None:
    _answers.clear()
