"""The configured owner channel: delivery through it, and the way out when Slack cannot see it."""

from collections.abc import Callable
from dataclasses import dataclass

from teatree.core.backend_protocols import CHANNEL_NOT_FOUND, MessagingBackend
from teatree.core.factory.health_signal import HealthSignal

UNREACHABLE_KIND = "owner_channel_unreachable"

Delivered = tuple[str, str, str]


@dataclass(frozen=True)
class InChannel:
    """*backend* with *channel* in the place of a private chat, so a channel card takes the one delivery path."""

    backend: MessagingBackend
    channel: str

    def open_dm(self, _user_id: str) -> str:
        return self.channel

    def __getattr__(self, name: str) -> object:
        return getattr(self.backend, name)


def delivered_or_to_the_user(
    delivered: Delivered, backend: MessagingBackend, user_id: str, retry: Callable[[MessagingBackend], Delivered]
) -> Delivered:
    """*delivered*, unless Slack cannot see its channel: then a signal is raised and the user's id is addressed."""
    if CHANNEL_NOT_FOUND not in delivered[2]:
        return delivered
    from teatree.core.models.known_issue import KnownIssue

    KnownIssue.objects.record_reactive(
        HealthSignal(
            fingerprint=f"{UNREACHABLE_KIND}:{delivered[0]}",
            severity=KnownIssue.Severity.CRITICAL,
            kind=UNREACHABLE_KIND,
            summary=f"Slack cannot see the configured owner channel {delivered[0]}: owner messages are addressed to "
            "the user instead; set the owner channel to one the bot can see",
        )
    )
    return retry(InChannel(backend, user_id))
