"""A webhook secret read from its mounted file at each delivery: absent reads as none, unreadable as unavailable."""

from teatree.secret_store.factory_secrets import first_line
from teatree.secret_store.secret_label import SecretLabel
from teatree.utils.mounted_secrets import MOUNT_DIR_SETTING, mount_directory


class WebhookSecretUnavailableError(RuntimeError):
    """The secret may exist but cannot be read now, so the delivery is answered as unavailable, never unsigned."""


def webhook_secret(row: SecretLabel) -> str:
    """The first line of *row*'s mounted file; ``""`` when the instance mounts no such file."""
    directory = mount_directory()
    if directory is None:
        msg = f"{MOUNT_DIR_SETTING} names no secrets directory"
        raise WebhookSecretUnavailableError(msg)
    try:
        return first_line((directory / row.ids.cluster).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"{row.ids.cluster} could not be read ({type(exc).__name__})"
        raise WebhookSecretUnavailableError(msg) from exc
