"""The one reader of a deployed venue's secrets: the Secret Manager file of each name's container, read at each use.

On a venue that mounts its secrets (``FACTORY_SECRET_DIR``) every name is read here and nowhere else; the only
names written, through the secret writer, are a person's approval consent and what the dashboard's own set-up obtained.
Unavailable names appear in :func:`unread_containers`. An unreadable model credential raises a typed read failure for
routing.
"""

import hashlib
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.secret_store import secret_registry, set_up_secret, user_secret_ids
from teatree.secret_store.factory_secrets import first_line
from teatree.utils.mounted_secrets import mount_directory
from teatree.utils.secrets import AccountListingError, AccountPool, AccountReadError, SourcedAccount

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from teatree.ops.models import UserSecret

logger = logging.getLogger(__name__)

NO_CONTAINER = "no container"
_ACCOUNT_ROWS = {"oauth": secret_registry.CLAUDE_LOGIN, "api_key": secret_registry.ANTHROPIC_API_KEY}
_MODEL_ROWS = (*_ACCOUNT_ROWS.values(), *secret_registry.INSTANCE_MODEL_ACCOUNTS.values())
_UNREAD: dict[str, str] = {}
_SERVED_BY: dict[str, str] = {}


def unread_containers() -> dict[str, str]:
    """Each name this process asked for and found no value in its mount, with its container and why."""
    return dict(_UNREAD)


def forget_unread() -> None:
    _UNREAD.clear()


def _unread(name: str, container: str, why: str) -> None:
    if name not in _UNREAD:
        logger.warning("factory secret %s is not mounted: %s (%s)", name, container, why)
    _UNREAD[name] = f"{container} ({why})"


def mounted_container(name: str) -> str | None:
    try:
        return secret_registry.cluster_id(name)
    except user_secret_ids.UserSecretIdError:
        return None


def read_mounted(name: str) -> str | None:
    """The value *name* holds in its container now, or ``None`` when the venue mounts no such file or key."""
    directory = mount_directory()
    if directory is None:
        return None
    container = mounted_container(name)
    if container is None:
        _unread(name, NO_CONTAINER, "the registry names none")
        return None
    row = secret_registry.find(name)
    text = _container_text(
        directory / container, name, optional=row is not None and row.optional, model=row in _MODEL_ROWS
    )
    if text is None or container not in secret_registry.MAP_CONTAINERS:
        return text
    entries = _container_map(text, container, name)
    value = entries.get(name)
    if value is None:
        _unread(name, container, "no such key")
    return value


def mounted_accounts(kind: str, owner: str = "") -> list[str] | None:
    """The mounted inventory, or only the active personal accounts of a named owner."""
    return _listed_accounts(kind, owner, inventory=True)


def accounts_for_pool(kind: str, owner: str) -> list[SourcedAccount] | None:
    accounts = _listed_accounts(kind, owner, inventory=False)
    if accounts is None:
        return None
    pool = AccountPool.for_selection(kind, owner)
    return [SourcedAccount(entry, pool) for entry in accounts]


def is_instance_model_entry(kind: str, entry: str) -> bool:
    row = secret_registry.INSTANCE_MODEL_ACCOUNTS.get(kind)
    return row is not None and entry == row.label


def has_model_enrollment(owner: str) -> bool:
    return mount_directory() is not None and _registered_model_rows(owner).exists()


def _listed_accounts(kind: str, owner: str, *, inventory: bool) -> list[str] | None:
    directory, row = mount_directory(), _ACCOUNT_ROWS.get(kind)
    if directory is None or row is None:
        return None
    prefix = row.ids.cluster.split("<", 1)[0]
    mounted = _entries(directory)
    files = [name for name, entry in mounted.items() if name.startswith(prefix) and (not inventory or entry.is_file())]
    if owner:
        owned = _registered_containers(row, files, owner=owner)
        files = [name for name in files if name in owned]
    elif not inventory and files:
        if set(files).difference(_registered_containers(row, files)):
            message = "the mounted account listing contains an account with no recorded owner"
            raise AccountListingError(message)
        files = []
    accounts = [(name, row.instance(name.removeprefix(prefix))) for name in files]
    entries = [account for name, account in accounts if mounted_container(account) == name]
    service = secret_registry.INSTANCE_MODEL_ACCOUNTS[kind]
    if not owner and (entry := mounted.get(service.ids.cluster)) is not None and (not inventory or entry.is_file()):
        entries.append(service.label)
    return entries


def _registered_model_rows(owner: str) -> "QuerySet[UserSecret]":
    from teatree.ops.models import UserSecret
    from teatree.user_secrets.personal_access import operator_of

    rows = UserSecret.objects.filter(kind__in=[row.user_kind for row in _ACCOUNT_ROWS.values()])
    if not owner:
        return rows
    operator = operator_of(owner)
    return rows.none() if operator is None else rows.filter(operator=operator, state=UserSecret.State.ACTIVE)


def _registered_containers(row: secret_registry.SecretLabel, files: list[str], *, owner: str = "") -> frozenset[str]:
    rows = _registered_model_rows(owner).filter(kind=row.user_kind, container_id__in=files)
    return frozenset(rows.values_list("container_id", flat=True))


def _entries(directory: Path) -> dict[str, Path]:
    try:
        return {entry.name: entry for entry in sorted(directory.iterdir())}
    except OSError as exc:
        message = "the mounted account listing could not be read"
        raise AccountListingError(message) from exc


def _container_text(path: Path, name: str, *, optional: bool, model: bool) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        if isinstance(exc, FileNotFoundError) and (not model or not path.is_symlink()):
            if not optional:
                _unread(name, path.name, "no such file")
            return None
        _unread(name, path.name, "the file is unreadable")
        if model:
            message = "a mounted model credential could not be read"
            raise AccountReadError(message) from exc
        return None


def _container_map(text: str, container: str, name: str) -> dict[str, str]:
    try:
        entries = json.loads(text)
    except ValueError:
        entries = None
    if not isinstance(entries, dict):
        _unread(name, container, "it holds no JSON object")
        return {}
    return {key: value for key, value in entries.items() if isinstance(value, str)}


class MountedSecretStore:
    """The overlay resolver: a venue that mounts its secrets reads every name from them and writes few."""

    @staticmethod
    def homes(_name: str) -> bool:
        return mount_directory() is not None

    @staticmethod
    def reveal(name: str) -> str | None:
        from teatree.ops.models.user_secret import REMOVED_VALUE

        if stored := set_up_secret.stored_here(name):
            return stored
        mounted = read_mounted(name)
        value = None if mounted is None else first_line(mounted)
        if value == REMOVED_VALUE:
            return None
        if value:
            _SERVED_BY[MountedSecretStore._digest(value)] = name
        return value or None

    @staticmethod
    def store(name: str, value: str) -> None:
        """What the dashboard's set-up obtained and a person's approval consent are written; other names are refused."""
        from teatree.user_secrets import consent

        if set_up_secret.covers(name):
            set_up_secret.store(name, value)
            return
        consent.store(name, value)

    @staticmethod
    def write_refusal(name: str) -> str:
        from teatree.user_secrets import consent

        if set_up_secret.covers(name):
            return set_up_secret.write_refusal(name)
        return "" if consent.writable(name) else f"{name!r} is no active consent the secret writer could renew now"

    @staticmethod
    def forget(name: str) -> bool:
        from teatree.user_secrets import consent

        return consent.forget(name)

    @staticmethod
    def names_under(prefix: str) -> frozenset[str]:
        folder = f"{prefix.rstrip('/')}/"
        accounts = (account for kind in _ACCOUNT_ROWS for account in mounted_accounts(kind) or [])
        children = (account.removeprefix(folder) for account in accounts if account.startswith(folder))
        return frozenset(child for child in children if child and "/" not in child)

    @classmethod
    def replacement_for(cls, rejected: str) -> str | None:
        """What replaces *rejected*, a value a mounted name served and a service refused; else ``None``."""
        name = _SERVED_BY.get(cls._digest(rejected))
        current = None if name is None else cls.reveal(name)
        if not current or current == rejected:
            return None
        from teatree.core.backend_factory import reset_backend_caches

        reset_backend_caches()
        return current

    @staticmethod
    def _digest(value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()
