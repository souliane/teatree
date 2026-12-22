"""The one lookup of the registered forge-write guard, which every forge write and its records ask first."""

from collections.abc import Callable
from typing import Literal, Protocol, overload

import httpx
from django.core.exceptions import ImproperlyConfigured

type Send = Callable[[object], httpx.Response]


class ForgeWritesHook(Protocol):
    def write(self, client: object, method: str, endpoint: str, payload: object, send: Send) -> httpx.Response: ...

    def guarded_glab(
        self, token: str, method: str, location: str, fields: dict[str, str], run: Callable[[dict[str, str]], str]
    ) -> str: ...

    def neutralize_quick_actions(self, text: str) -> str: ...

    def remember_audit(self, audit: object) -> None: ...

    def log_receipt(self, key: str, text: str, artifact_url: str, message: object = None) -> None: ...


@overload
def forge_write_hook(*, unreadable: str = "the write cannot be vetted", required: Literal[True]) -> ForgeWritesHook: ...


@overload
def forge_write_hook(
    *, unreadable: str | None = "the write cannot be vetted", required: bool = False
) -> ForgeWritesHook | None: ...


def forge_write_hook(
    *, unreadable: str | None = "the write cannot be vetted", required: bool = False
) -> ForgeWritesHook | None:
    """The guard an overlay registers.

    An unreadable registry withholds the act *unreadable* names, or reads as no guard when it is ``None``;
    *required* withholds the write when no overlay registers a guard.
    """
    from teatree.core.overlay_loader import get_all_overlays
    from teatree.core.send_proxy import OutboundBlockedError

    try:
        hooks = (registered.forge_writes for registered in get_all_overlays().values())
        hook = next(filter(None, hooks), None)
    except ImproperlyConfigured as exc:
        if unreadable is None:
            return None
        msg = f"the overlay registry is unreadable, so {unreadable}"
        raise OutboundBlockedError(msg) from exc
    if hook is None and required:
        msg = "no forge-write guard is registered, so the write is withheld"
        raise OutboundBlockedError(msg)
    return hook
