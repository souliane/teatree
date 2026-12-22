"""The forge issue reads of a start without a card: the issue as intake reads it, and who made a label or assignment."""

import re
from collections.abc import Collection
from dataclasses import dataclass
from functools import lru_cache

import httpx

from teatree.core.intake.label_admission import payload_labels
from teatree.core.overlay_loader import get_overlay
from teatree.forge_client.gitlab_issues import GitLabIssues
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.ticket_intake.factory_presence import issue_key
from teatree.types import RawAPIDict
from teatree.utils.run import redact_secrets

_CAUSE_LENGTH = 160


class LabelHistoryUnreadableError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class _IssueVersion:
    project: str
    iid: int
    updated_at: str
    labels: tuple[str, ...]


def _authoring_token(project: str) -> str:
    try:
        return GitLabIssues.authoring_token(get_overlay(FACTORY_OVERLAY).config, project)
    except ValueError as exc:
        raise LabelHistoryUnreadableError(str(exc)) from exc


@lru_cache(maxsize=512)
def _system_notes(version: _IssueVersion) -> tuple[RawAPIDict, ...]:
    forge = GitLabIssues(token=_authoring_token(version.project), purpose="intake")
    return tuple(forge.system_notes(version.project, version.iid))


@lru_cache(maxsize=512)
def _label_events(version: _IssueVersion) -> tuple[RawAPIDict, ...]:
    forge = GitLabIssues(token=_authoring_token(version.project), purpose="intake")
    return tuple(forge.label_events(version.project, version.iid))


def _version_of(issue: RawAPIDict, url: str) -> _IssueVersion:
    if (key := issue_key(url)) is None:
        msg = f"{url!r} is not a GitLab issue URL"
        raise LabelHistoryUnreadableError(msg)
    updated_at = issue.get("updated_at")
    return _IssueVersion(*key, updated_at if isinstance(updated_at, str) else "", tuple(sorted(payload_labels(issue))))


def _is_add_of(event: RawAPIDict, label: str) -> bool:
    named = event.get("label")
    return event.get("action") == "add" and isinstance(named, dict) and named.get("name") == label


def _event_order(event: RawAPIDict) -> tuple[str, int]:
    created_at, event_id = event.get("created_at"), event.get("id")
    return (created_at if isinstance(created_at, str) else "", event_id if isinstance(event_id, int) else 0)


def _applier_of(event: RawAPIDict) -> str:
    user = event.get("user")
    handle = user.get("username") if isinstance(user, dict) else None
    if not isinstance(handle, str) or not handle.strip():
        msg = "the latest add event names no user"
        raise LabelHistoryUnreadableError(msg)
    return handle.strip()


def read_issue(url: str) -> RawAPIDict:
    """The issue *url* names, read with the factory's authoring credential, as intake reads it."""
    if (key := issue_key(url)) is None:
        msg = f"{url!r} is not a GitLab issue URL"
        raise LabelHistoryUnreadableError(msg)
    token = _authoring_token(key[0])
    try:
        return GitLabIssues(token=token, purpose="intake").get(*key)
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        raise LabelHistoryUnreadableError(redact_secrets(f"{type(exc).__name__}: {exc}")[:_CAUSE_LENGTH]) from exc


def label_applier(issue: RawAPIDict, url: str, label: str) -> str:
    version = _version_of(issue, url)
    try:
        events = _label_events(version)
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        cause = redact_secrets(f"{type(exc).__name__}: {exc}")[:_CAUSE_LENGTH]
        raise LabelHistoryUnreadableError(cause) from exc
    adds = [event for event in events if _is_add_of(event, label)]
    if not adds:
        msg = f"the label history has no event adding {label}"
        raise LabelHistoryUnreadableError(msg)
    return _applier_of(max(adds, key=_event_order))


_ASSIGNED_TO = re.compile(r"\bassigned to (?P<assigned>.*?)(?: and unassigned |$)")
_MENTION = re.compile(r"@([\w.\-]+)")


def _names_assignment_of(note: RawAPIDict, identities: Collection[str]) -> bool:
    match = _ASSIGNED_TO.search(str(note.get("body", "")))
    return bool(match) and any(m.casefold() in identities for m in _MENTION.findall(match["assigned"]))


def assignment_applier(issue: RawAPIDict, url: str, identities: Collection[str]) -> str:
    """Who last assigned the issue to one of *identities*, read from its system notes; raises when it cannot be read."""
    version = _version_of(issue, url)
    try:
        notes = _system_notes(version)
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        cause = redact_secrets(f"{type(exc).__name__}: {exc}")[:_CAUSE_LENGTH]
        raise LabelHistoryUnreadableError(cause) from exc
    wanted = {identity.casefold() for identity in identities}
    note = next((note for note in notes if _names_assignment_of(note, wanted)), None)
    author = note.get("author") if note else None
    handle = author.get("username") if isinstance(author, dict) else None
    if not isinstance(handle, str) or not handle.strip():
        msg = "the issue history has no event assigning it to the factory"
        raise LabelHistoryUnreadableError(msg)
    return handle.strip()
