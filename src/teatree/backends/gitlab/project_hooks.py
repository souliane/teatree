import base64
import binascii
from dataclasses import dataclass

import httpx

from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.event_vocabulary import HOOK_FLAG_BY_FAMILY
from teatree.core.backend_protocols import BackendResolutionError
from teatree.types import RawAPIDict

HOOK_EVENTS = dict.fromkeys(HOOK_FLAG_BY_FAMILY.values(), True)
WHSEC_PREFIX = "whsec_"
SIGNING_KEY_BYTES = 32


class ProjectNotFoundError(LookupError):
    pass


class HookInventoryUnreadableError(RuntimeError):
    pass


class InvalidSigningTokenError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class HookTarget:
    url: str
    signing_token: str


def checked_signing_token(raw: str) -> str:
    """The relay's signing token as GitLab takes it, ``whsec_`` and base64 of a 32-byte key; never quoted back."""
    token = raw.strip()
    try:
        key = base64.b64decode(token.removeprefix(WHSEC_PREFIX), validate=True)
    except binascii.Error:
        key = b""
    if not token.startswith(WHSEC_PREFIX) or len(key) != SIGNING_KEY_BYTES:
        msg = f"the signing token must be {WHSEC_PREFIX}<base64 of a {SIGNING_KEY_BYTES}-byte key>"
        raise InvalidSigningTokenError(msg)
    return token


def ensure_project_hook(api: GitLabAPI, project: str, target: HookTarget, *, dry_run: bool = False) -> str:
    """Make *project* deliver merge request, note, pipeline, push and issue events to the target; says what it did.

    Preview and apply both need a complete hook inventory. An unreadable project gets no change.
    A matching URL gets the event flags and signing token on each apply, including rotations.
    """
    reading = read_project_hooks(api, project)
    if reading.unreadable:
        raise HookInventoryUnreadableError(reading.unreadable)
    endpoint = reading.endpoint
    wanted = {**HOOK_EVENTS, "signing_token": target.signing_token}
    existing = next((hook for hook in reading.hooks if hook.url == target.url), None)
    if existing is None:
        if not dry_run:
            api.post_json(endpoint, {"url": target.url, "enable_ssl_verification": True, **wanted})
        return "created"
    if not dry_run:
        api.put_json(f"{endpoint}/{existing.hook_id}", wanted)
    return "given its signing token"


@dataclass(frozen=True, slots=True)
class ProjectHook:
    hook_id: int
    url: str
    families: frozenset[str]


@dataclass(frozen=True, slots=True)
class HooksReading:
    """What a project's hooks are, or why they could not be read; a hook that is not there is never inferred."""

    project: str
    hooks: tuple[ProjectHook, ...] = ()
    unreadable: str = ""
    endpoint: str = ""

    def problems(self, url: str) -> list[str]:
        """What is wrong with the hook that should deliver to *url*; every hook is judged when no *url* is given."""
        if self.unreadable:
            return []
        judged = [hook for hook in self.hooks if not url or hook.url == url]
        if not judged:
            others = ", ".join(hook.url for hook in self.hooks)
            return [f"no hook delivers to {url}" + (f" (it has {others})" if others else "") if url else "no hook"]
        wanted = set(HOOK_FLAG_BY_FAMILY)
        return [
            f"hook {hook.hook_id} lacks {family} events" for hook in judged for family in sorted(wanted - hook.families)
        ]


def _hook_of(raw: RawAPIDict) -> ProjectHook:
    if not isinstance(raw, dict) or not isinstance(url := raw.get("url"), str) or not url.strip():
        msg = "hook has no URL"
        raise ValueError(msg)
    raw_id = raw.get("id")
    if isinstance(raw_id, bool) or not isinstance(raw_id, (int, str)) or (hook_id := int(raw_id)) < 1:
        msg = "hook has no valid id"
        raise ValueError(msg)
    families = frozenset(family for family, flag in HOOK_FLAG_BY_FAMILY.items() if raw.get(flag) is True)
    return ProjectHook(hook_id=hook_id, url=url, families=families)


def read_project_hooks(api: GitLabAPI, project: str) -> HooksReading:
    """Resolve the project and read every hook before judging its configuration."""
    try:
        if (info := api.resolve_project(project)) is None:
            raise ProjectNotFoundError(project)
        endpoint = f"projects/{info.project_id}/hooks"
        hooks = tuple(_hook_of(row) for row in api.get_json_paginated(endpoint, require_list=True))
    except httpx.HTTPStatusError as refusal:
        status = refusal.response.status_code
        needs = " (needs Maintainer)" if status in {401, 403} else ""
        return HooksReading(project, unreadable=f"HTTP {status}{needs}")
    except (httpx.RequestError, BackendResolutionError) as exc:
        return HooksReading(project, unreadable=type(exc).__name__)
    except (KeyError, TypeError, ValueError) as exc:
        return HooksReading(project, unreadable=f"incomplete project hook inventory ({type(exc).__name__})")
    return HooksReading(project, hooks=hooks, endpoint=endpoint)
