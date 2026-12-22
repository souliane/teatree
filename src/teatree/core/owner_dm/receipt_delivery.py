"""Delivery of the after-receipt message: the overlay's receipt log when it has one, the owner DM otherwise.

Split from :mod:`teatree.core.on_behalf_post_receipt`, which reaches this module at call time.
"""

from teatree.core import notify
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.overlays.forge_write_hook import forge_write_hook
from teatree.utils.slack_links import SlackMessage


def deliver_receipt(*, key: str, text: str, artifact_url: str, message: SlackMessage | None = None) -> None:
    forge_writes = forge_write_hook(unreadable=None)
    if forge_writes is not None:
        forge_writes.log_receipt(key, text, artifact_url, message)
        return
    if message is not None:
        text = f"{text}\n{message.mrkdwn}"
    notify.notify_user(
        text,
        kind=notify.NotifyKind.INFO,
        idempotency_key=key,
        audience=NotifyAudience.COLLEAGUE_ACTION,
    )
