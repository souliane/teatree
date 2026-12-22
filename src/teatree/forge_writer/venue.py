"""Where this process stands: whether product writes go through the forge writer, and where the metadata server is."""

import os
from collections.abc import Mapping

from teatree.deployment_mode import is_personal
from teatree.secret_store.factory_secrets import METADATA_GUARD_SETTING
from teatree.utils.forge import GITLAB_API_URL

SOCKET_SETTING = "FACTORY_FORGE_WRITER_SOCKET"
API_SETTING = "FACTORY_FORGE_WRITER_GITLAB_API"
METADATA_ADDRESS_SETTING = "FACTORY_METADATA_ADDRESS"
DEFAULT_METADATA_ADDRESS = "169.254.169.254:80"


def pinned_api() -> str:
    return (os.environ.get(API_SETTING) or GITLAB_API_URL).rstrip("/")


def writer_socket() -> str:
    return os.environ.get(SOCKET_SETTING, "").strip()


def writes_with_its_own_login() -> bool:
    """A personal instance whose forge login is its owner's and that has no forge writer to ask."""
    return is_personal() and not writer_socket()


def metadata_address(env: Mapping[str, str] | None = None) -> str:
    settings = os.environ if env is None else env
    return settings.get(METADATA_ADDRESS_SETTING, "").strip() or DEFAULT_METADATA_ADDRESS


def metadata_guard_opted_out() -> bool:
    return os.environ.get(METADATA_GUARD_SETTING, "").strip() == "off"
