"""The factory GitHub App's manifest: what it may read and write, and the deliveries it asks for.

The App writes one thing: the factory's pull requests where it is installed (``pull_requests: write``); every other
permission reads. :data:`WRITE_ALLOWED` is the one list of what it may write.
"""

import json
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from teatree.core.intake.github_events import APP_EVENTS, LIFECYCLE_EVENT_NAMES
from teatree.types import RawAPIDict
from teatree.utils.receiver_address import GITHUB_HOOK_PATH

WRITE_ALLOWED = frozenset({"pull_requests"})


@dataclass(frozen=True, slots=True)
class Permission:
    name: str
    access: Literal["read", "write"]
    capability: str
    events: tuple[str, ...] = ()


PERMISSIONS = (
    Permission("metadata", "read", "identify repositories by their numeric id"),
    Permission("contents", "read", "read commits and files", ("push",)),
    Permission(
        "pull_requests",
        "write",
        "open and update the factory's pull requests; read reviews and review comments",
        ("pull_request", "pull_request_review", "pull_request_review_comment"),
    ),
    Permission("issues", "read", "read issues and issue comments", ("issues", "issue_comment")),
    Permission("checks", "read", "read check suites", ("check_suite",)),
)


class ManifestError(ValueError):
    pass


def manifest_problems() -> list[str]:
    """What is wrong with :data:`PERMISSIONS`: a write never allowed, a row with no capability, an event uncovered."""
    problems = [f"{row.name}: no capability row" for row in PERMISSIONS if not row.capability.strip()]
    problems += [
        f"{row.name}: write access is never granted"
        for row in PERMISSIONS
        if row.access == "write" and row.name not in WRITE_ALLOWED
    ]
    covered = set(LIFECYCLE_EVENT_NAMES).union(*(row.events for row in PERMISSIONS))
    return problems + [f"{event}: no granting permission" for event in sorted(set(APP_EVENTS) - covered)]


def checked_hook_url(url: str) -> str:
    """The receiver's public address for GitHub: https, a host, and the receiver's GitHub route."""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.path != GITHUB_HOOK_PATH or parts.query or parts.fragment:
        msg = f"the hook URL must be https://<host>{GITHUB_HOOK_PATH}, the receiver's GitHub route"
        raise ManifestError(msg)
    return url


def build_manifest(*, name: str, hook_url: str, redirect_url: str) -> RawAPIDict:
    if problems := manifest_problems():
        raise ManifestError("; ".join(problems))
    parts = urlsplit(checked_hook_url(hook_url))
    return {
        "name": name,
        "url": f"{parts.scheme}://{parts.netloc}",
        "description": "Forge events and the factory's pull requests for one factory instance",
        "hook_attributes": {"url": hook_url, "active": True},
        "redirect_url": redirect_url,
        "public": False,
        "default_permissions": {row.name: row.access for row in PERMISSIONS},
        "default_events": sorted(set(APP_EVENTS) - set(LIFECYCLE_EVENT_NAMES)),
    }


def manifest_json(manifest: RawAPIDict) -> str:
    return json.dumps(manifest, indent=2, sort_keys=True)
