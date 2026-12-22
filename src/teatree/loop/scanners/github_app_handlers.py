"""Housekeeping handlers that keep the GitHub App installation ledger in step with GitHub's lifecycle deliveries.

A new installation and every repository it adds are recorded as pending; only the owner's confirmation makes a
repository's deliveries admitted. A removed repository and a deleted installation leave the ledger.
"""

from dataclasses import dataclass, field
from typing import Self

from teatree.core.intake.github_events import INSTALLATION, INSTALLATION_REPOSITORIES
from teatree.core.models import GitHubAppInstallation, IncomingEvent
from teatree.core.views._github_record import object_id, part, text
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.event_handler_types import EventHandler, HandlerRegistry
from teatree.loop.scanners.event_reactions.loops import HOUSEKEEPING_LOOP
from teatree.types import RawAPIDict

_INSTALLATION_ACTIONS = frozenset({"created", "deleted", "suspend", "unsuspend"})
_REPOSITORY_ACTIONS = frozenset({"added", "removed"})


def _repo_ids(payload: RawAPIDict, key: str) -> list[int]:
    listed = payload.get(key)
    entries = listed if isinstance(listed, list) else []
    return [repo_id for entry in entries if isinstance(entry, dict) and (repo_id := object_id(entry, "id"))]


@dataclass(frozen=True, slots=True)
class _Delivery:
    app_id: int
    installation_id: int
    account_login: str
    payload: RawAPIDict = field(repr=False)

    @classmethod
    def from_event(cls, event: IncomingEvent) -> Self | None:
        payload = event.payload_json if isinstance(event.payload_json, dict) else {}
        installation = part(payload, "installation")
        app_id = GitHubAppInstallation.objects.app_id_of(event.signer)
        installation_id = object_id(installation, "id")
        if app_id is None or installation_id is None:
            return None
        return cls(app_id, installation_id, text(part(installation, "account"), "login"), payload)

    def repo_ids(self, key: str) -> list[int]:
        return _repo_ids(self.payload, key)

    def known(self) -> GitHubAppInstallation | None:
        return GitHubAppInstallation.objects.filter(app_id=self.app_id, installation_id=self.installation_id).first()

    def observed(self) -> GitHubAppInstallation:
        return GitHubAppInstallation.objects.observed(
            app_id=self.app_id, installation_id=self.installation_id, account_login=self.account_login
        )


def on_installation(event: IncomingEvent) -> list[ScanSignal]:
    if (delivery := _Delivery.from_event(event)) is None:
        return []
    if event.action == "created":
        delivery.observed().add_pending(delivery.repo_ids("repositories"))
    elif (known := delivery.known()) is not None:
        if event.action == "deleted":
            known.delete()
        elif event.action == "suspend":
            known.suspend()
        else:
            known.unsuspend()
    return []


def on_repositories(event: IncomingEvent) -> list[ScanSignal]:
    if (delivery := _Delivery.from_event(event)) is None:
        return []
    if event.action == "added":
        delivery.observed().add_pending(delivery.repo_ids("repositories_added"))
    elif (known := delivery.known()) is not None:
        known.narrow(delivery.repo_ids("repositories_removed"))
    return []


APP_HANDLERS = (
    EventHandler(
        source=IncomingEvent.Source.GITHUB,
        event_name=INSTALLATION,
        loop=HOUSEKEEPING_LOOP,
        handle=on_installation,
        actions=_INSTALLATION_ACTIONS,
    ),
    EventHandler(
        source=IncomingEvent.Source.GITHUB,
        event_name=INSTALLATION_REPOSITORIES,
        loop=HOUSEKEEPING_LOOP,
        handle=on_repositories,
        actions=_REPOSITORY_ACTIONS,
    ),
)


def register_app_handlers(registry: HandlerRegistry) -> None:
    for handler in APP_HANDLERS:
        registry.register(handler)
