"""The GitHub replay driver: it lists what changed in a repository since its cursor and hands each change to ``ingest``.

Like the GitLab one it decides nothing: each change becomes the delivery GitHub would have sent, so a delivery and a
replay of one change share their key (``_github_record.change_key``) and make one row, and the reactions decide.
"""

import logging
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from urllib.parse import urlencode

from django.utils import timezone

from teatree.core.intake.forge_ingest_counting import count_ingest
from teatree.core.intake.supersession import forge_version
from teatree.core.models.incoming_event import IncomingEvent
from teatree.core.models.replay_cursor import ReplayCursor
from teatree.core.overlay import OverlayBase
from teatree.core.overlay_url import get_overlay_for_url
from teatree.core.views._github_poll_payload import (
    check_suite_payload,
    issue_payload,
    pull_request_payload,
    push_payload,
    review_payload,
)
from teatree.core.views._github_record import github_ingestion_record, object_id
from teatree.core.views._webhook_persistence import ingest
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.replay_driver import FIRST_LOOKBACK, FIRST_REACH, OVERLAP, PAGE, Replayed, replay_each
from teatree.types import RawAPIDict
from teatree.utils.forge import FORGE_HOSTS
from teatree.utils.throttled_log import warn_throttled

logger = logging.getLogger(__name__)

#: A busier window than this many pages of changed pull requests stops the replay, and the cursor stays.
_MAX_PULL_PAGES = 10


class GitHubReplayApi(Protocol):
    def get_json(self, endpoint: str) -> object: ...

    def get_json_paginated(self, endpoint: str, *, items_key: str = "") -> list[RawAPIDict]: ...


class GitHubReplayRefusedError(RuntimeError):
    pass


def github_replay_reads(slug: str, overlay: OverlayBase | None = None) -> GitHubReplayApi | None:
    from teatree.backends.github.replay_reads import replay_reads

    owner = overlay or get_overlay_for_url(f"https://{FORGE_HOSTS['github']}/{slug}")
    return replay_reads(slug, bot_token=owner.config.get_github_token())


def _changed_since(stamp: object, since: datetime, *, require_time: bool = False) -> bool:
    version = forge_version(stamp)
    if require_time and version is None:
        msg = "GitHub returned a change without its update time"
        raise GitHubReplayRefusedError(msg)
    return version is not None and version >= since.timestamp()


def _object(found: object, what: str) -> RawAPIDict:
    if not isinstance(found, dict):
        msg = f"GitHub answered {what} with no object"
        raise GitHubReplayRefusedError(msg)
    return found


def _repository(api: GitHubReplayApi, slug: str) -> RawAPIDict:
    repository = _object(api.get_json(f"repos/{slug}"), f"repository {slug}")
    if not isinstance(repository.get("id"), int) or not isinstance(repository.get("default_branch"), str):
        msg = f"GitHub answered repository {slug} without its id or default branch"
        raise GitHubReplayRefusedError(msg)
    return repository


def _changed_pulls(api: GitHubReplayApi, slug: str, since: datetime) -> Iterator[RawAPIDict]:
    """The pull requests changed since *since*, newest first: GitHub's pull listing takes no time filter."""
    for page in range(1, _MAX_PULL_PAGES + 1):
        query = urlencode({"state": "all", "sort": "updated", "direction": "desc", "per_page": PAGE, "page": page})
        listed = api.get_json(f"repos/{slug}/pulls?{query}")
        if not isinstance(listed, list) or not all(isinstance(pull, dict) for pull in listed):
            msg = f"GitHub answered the pull requests of {slug} with no list of objects"
            raise GitHubReplayRefusedError(msg)
        for pull in listed:
            if not _changed_since(pull.get("updated_at"), since, require_time=True):
                return
            yield pull
        if len(listed) < PAGE:
            return
    msg = f"more than {_MAX_PULL_PAGES * PAGE} pull requests of {slug} changed since {since:%Y-%m-%d %H:%M}"
    raise GitHubReplayRefusedError(msg)


def _ingest(event: str, payload: RawAPIDict) -> Replayed:
    try:
        record = github_ingestion_record(
            event=event, payload=payload, delivery="", signer="", origin=IncomingEvent.Origin.POLL
        )
    except ValueError as refusal:
        repository = payload.get("repository")
        name = repository.get("full_name") if isinstance(repository, dict) else ""
        logger.warning("github replay: a %s change of %s was skipped, %s", event, name, refusal)
        count_ingest("github:replay_skipped")
        return Replayed(skipped=1)
    return Replayed.of(ingest(record))


def _unreadable(scanner: str, slug: str) -> Replayed:
    warn_throttled(
        logger,
        f"{scanner}-unreadable:{slug}",
        "%s: no bot token and no App read token reads %s; its cursor stays until one does",
        scanner,
        slug,
    )
    return Replayed()


@dataclass(slots=True)
class GitHubReplayScanner:
    """Replay the pull requests, their reviews and check suites, and the default branch's head, since each cursor."""

    projects: Callable[[], Mapping[str, datetime | None]]
    reads: Callable[[str], GitHubReplayApi | None] = github_replay_reads
    name: str = "github_replay"

    def scan(self) -> list[ScanSignal]:
        projects = self.projects()
        replay_each(self.name, projects, lambda slug: self.replay_project(slug, followed_since=projects[slug]))
        return []

    def replay_project(
        self, slug: str, *, since: datetime | None = None, followed_since: datetime | None = None
    ) -> Replayed:
        """Replay from *since*, else the cursor, else *followed_since*; the cursor moves after the whole listing."""
        if (api := self.reads(slug)) is None:
            return _unreadable(self.name, slug)
        repository = _repository(api, slug)
        key = ReplayCursor.project_key("github", slug)
        started = timezone.now()
        cursor = ReplayCursor.objects.read_until(project=key, family=ReplayCursor.MERGE_REQUESTS)
        first = max(followed_since, started - FIRST_REACH) if followed_since else started - FIRST_LOOKBACK
        from_when = since or cursor or first
        replayed = Replayed()
        for pull in _changed_pulls(api, slug, from_when):
            replayed += _ingest("pull_request", pull_request_payload(repository, pull))
            replayed += self._replay_reviews(api, slug, repository, pull, from_when)
            replayed += self._replay_suites(api, slug, repository, pull, from_when)
        replayed += self._replay_default_branch(api, slug, repository, from_when)
        ReplayCursor.objects.advance(project=key, family=ReplayCursor.MERGE_REQUESTS, to=started - OVERLAP)
        return replayed

    @staticmethod
    def _replay_reviews(
        api: GitHubReplayApi, slug: str, repository: RawAPIDict, pull: RawAPIDict, since: datetime
    ) -> Replayed:
        replayed = Replayed()
        for review in api.get_json_paginated(f"repos/{slug}/pulls/{pull.get('number')}/reviews?per_page={PAGE}"):
            if _changed_since(review.get("submitted_at"), since):
                replayed += _ingest("pull_request_review", review_payload(repository, pull, review))
        return replayed

    @staticmethod
    def _replay_suites(
        api: GitHubReplayApi, slug: str, repository: RawAPIDict, pull: RawAPIDict, since: datetime
    ) -> Replayed:
        head = pull.get("head")
        sha = head.get("sha") if isinstance(head, dict) else None
        if not isinstance(sha, str) or not sha.strip():
            msg = f"GitHub returned a changed pull request without a head commit for {slug}"
            raise GitHubReplayRefusedError(msg)
        suites = api.get_json_paginated(
            f"repos/{slug}/commits/{sha}/check-suites?per_page={PAGE}", items_key="check_suites"
        )
        ids = {object_id(suite, "id") for suite in suites}
        if None in ids or len(ids) != len(suites):
            msg = f"GitHub returned missing or duplicate check suite identities for {slug} at {sha}"
            raise GitHubReplayRefusedError(msg)
        replayed = Replayed()
        for suite in suites:
            status = suite.get("status")
            if not isinstance(status, str) or not status.strip():
                msg = f"GitHub returned a check suite without its status for {slug} at {sha}"
                raise GitHubReplayRefusedError(msg)
            if status == "completed" and _changed_since(suite.get("updated_at"), since, require_time=True):
                replayed += _ingest("check_suite", check_suite_payload(repository, suite))
        return replayed

    @staticmethod
    def _replay_default_branch(api: GitHubReplayApi, slug: str, repository: RawAPIDict, since: datetime) -> Replayed:
        """The newest commit the default branch gained since *since*, as the push a delivery would have reported."""
        branch = str(repository["default_branch"])
        query = urlencode({"sha": branch, "since": since.isoformat(), "per_page": 1})
        listed = api.get_json(f"repos/{slug}/commits?{query}")
        if not isinstance(listed, list) or not listed or not isinstance(listed[0], dict):
            return Replayed()
        return _ingest("push", push_payload(repository, branch=branch, commit=listed[0]))


@dataclass(slots=True)
class GitHubIssueReplayScanner:
    """Replay the issues that changed in each followed repository since its cursor, as their issue events."""

    projects: Callable[[], Mapping[str, datetime | None]]
    reads: Callable[[str], GitHubReplayApi | None] = github_replay_reads
    name: str = "github_issue_replay"

    def scan(self) -> list[ScanSignal]:
        replay_each(self.name, self.projects(), self.replay_project)
        return []

    def replay_project(self, slug: str, *, since: datetime | None = None) -> Replayed:
        if (api := self.reads(slug)) is None:
            return _unreadable(self.name, slug)
        repository = _repository(api, slug)
        key = ReplayCursor.project_key("github", slug)
        started = timezone.now()
        cursor = ReplayCursor.objects.read_until(project=key, family=ReplayCursor.ISSUES)
        from_when = since or cursor or started - FIRST_LOOKBACK
        query = urlencode(
            {"state": "all", "since": from_when.isoformat(), "sort": "updated", "direction": "asc", "per_page": PAGE}
        )
        replayed = Replayed()
        for issue in api.get_json_paginated(f"repos/{slug}/issues?{query}"):
            # The issue listing names pull requests too; those are the pull replay's.
            if "pull_request" not in issue:
                replayed += _ingest("issues", issue_payload(repository, issue))
        ReplayCursor.objects.advance(project=key, family=ReplayCursor.ISSUES, to=started - OVERLAP)
        return replayed
