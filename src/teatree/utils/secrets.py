"""The secret facade: one reader/writer API over the store the overlay keeps its secrets in.

The installed store is :class:`ResolverStore` unless a test installs another. It asks the ONE overlay resolver an
overlay registers (``provisioning.secret_store``): a name the resolver holds is read, written, removed and listed
there; any other name reads as absent and a write or a removal of it is refused. Before the app registry is ready
(settings import) and while overlays are being discovered, nothing can be asked: a read answers "not available"
(``None``) without reaching any other store, and a write or a removal is refused.
"""

import logging
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol, override

from teatree.utils.mounted_secrets import mount_directory

logger = logging.getLogger(__name__)


class SecretStoreError(RuntimeError):
    """A store operation FAILED — the value is unknown, not absent.

    The distinction is the whole point: an absent entry is an answer a caller may act on, while an unreadable
    store is a failure that must reach the caller instead of degrading to ``""`` and being consumed as "no secret
    configured". See ``skills/rules`` § "External Read Failure Must Fail Loud".
    """

    @classmethod
    def not_ready(cls, key: str) -> "SecretStoreError":
        return cls(f"{key!r}: the secret store cannot be used before the app registry is ready")

    @classmethod
    def not_held(cls, key: str) -> "SecretStoreError":
        return cls(f"{key!r}: no overlay secret store holds this name, so it cannot be written or removed")

    @classmethod
    def refused_empty(cls, key: str, store: "SecretStore | None" = None) -> "SecretStoreError":
        return cls(f"refusing to write an empty value to {key!r} in {(store or _store()).label}")

    @classmethod
    def not_backed_up(cls, key: str, backup_key: str) -> "SecretStoreError":
        return cls(
            f"could not back up the existing value of {key!r} to {backup_key!r} — refusing to overwrite "
            f"an entry whose prior value would be unrecoverable"
        )

    @classmethod
    def not_written(cls, key: str) -> "SecretStoreError":
        return cls(f"writing {key!r} to the secret store failed — nothing was stored")


class SecretNotFoundError(RuntimeError):
    """A required secret is absent or empty in the secret store.

    Raised by :func:`read_pass_required` so a misconfigured credential fails at the point of misconfiguration —
    naming the key and how to set it — instead of surfacing later as an unauthenticated request.
    """

    @classmethod
    def absent(cls, key: str, store: "SecretStore | None" = None) -> "SecretNotFoundError":
        active = store or _store()
        return cls(f"secret {key!r} has no entry in {active.label} — set it with {active.remedy(key)}")

    @classmethod
    def empty(cls, key: str, store: "SecretStore | None" = None) -> "SecretNotFoundError":
        active = store or _store()
        return cls(f"secret {key!r} is empty in {active.label} — set it with {active.remedy(key)}")


class OverlayResolver(Protocol):
    """What an overlay registers as ``provisioning.secret_store``: the store it keeps the factory's secrets in."""

    def homes(self, name: str) -> bool: ...

    def reveal(self, name: str) -> str | None: ...

    def store(self, name: str, value: str) -> None: ...

    def write_refusal(self, name: str) -> str: ...

    def forget(self, name: str) -> bool: ...

    def names_under(self, prefix: str) -> frozenset[str]: ...


class NotReady:
    """The answer while the overlay registry cannot be asked: settings import or overlay discovery."""


NOT_READY = NotReady()


#: The resolver the overlays keep factory secrets in, or :data:`NOT_READY` while overlays are being discovered.
type OverlayStoreOffer = Callable[[], OverlayResolver | NotReady | None]


class OverlayStoreUnregisteredError(RuntimeError):
    pass


#: The injected store-read seam: given an entry name, return its secret (``""`` when absent). :func:`read_pass`
#: satisfies it; a test maps entries to canned values.
type SecretReader = Callable[[str], str]


def _first_line(value: str | None) -> str:
    lines = value.strip().splitlines() if value is not None else []
    return lines[0] if lines else ""


def read_pass(key: str) -> str:
    """Read a secret from the secret store: the first line of its value, or ``""`` when absent or not available.

    A read that FAILED raises :class:`SecretStoreError`: an unknown value is not an absent one. This reader cannot
    tell an absent secret from an empty one; when the caller cannot function without the value, use
    :func:`read_pass_required`. (The name is kept from the store this facade used to wrap.)
    """
    return _first_line(_store().read(key))


def read_pass_required(key: str) -> str:
    """Read a required secret, raising :class:`SecretNotFoundError` when it is absent or empty."""
    store = _store()
    raw = store.read(key)
    if raw is None:
        raise SecretNotFoundError.absent(key, store)
    value = _first_line(raw)
    if not value:
        raise SecretNotFoundError.empty(key, store)
    return value


def write_pass(key: str, value: str) -> bool:
    """Write through the secret store; return whether it succeeded."""
    return _store().write(key, value)


def write_pass_with_backup(key: str, value: str, *, echo: Callable[[str], object]) -> str:
    """Copy any existing value to ``<key>.bak-<UTC stamp>``, then write; return the backup key or ``""``.

    An overwrite is irreversible, so a backup that could not be written aborts the write rather than destroying a
    value nobody can get back.
    """
    if not value.strip():
        raise SecretStoreError.refused_empty(key, _store())
    backup_key = _back_up_existing(key, echo=echo)
    if not write_pass(key, value):
        raise SecretStoreError.not_written(key)
    return backup_key


def _back_up_existing(key: str, *, echo: Callable[[str], object]) -> str:
    from teatree.utils.secret_backups import backup_name

    existing = read_pass(key)
    if not existing:
        return ""
    backup_key = backup_name(key, datetime.now(UTC))
    try:
        backed_up = write_pass(backup_key, existing)
    except SecretStoreError as exc:
        raise SecretStoreError.not_backed_up(key, backup_key) from exc
    if not backed_up:
        raise SecretStoreError.not_backed_up(key, backup_key)
    echo(f"OK    Backed up the previous value to `{backup_key}` before overwriting.")
    return backup_key


def remove_pass(key: str) -> bool:
    """Remove an entry through the secret store; return whether it succeeded."""
    return _store().remove(key)


def pass_entry_names(prefix: str) -> frozenset[str]:
    """List the entry names directly under *prefix* through the secret store."""
    return _store().names(prefix)


def secret_writable(key: str) -> bool:
    return not secret_write_refusal(key)


def pass_entry_exists(key: str) -> bool:
    """Return ``True`` when *key* resolves to a non-empty entry."""
    return bool(read_pass(key))


class SecretStore(Protocol):
    label: str

    def read(self, key: str) -> str | None: ...

    def write(self, key: str, value: str) -> bool: ...

    def remove(self, key: str) -> bool: ...

    def names(self, prefix: str) -> frozenset[str]: ...

    def remedy(self, key: str) -> str: ...


class NotReadyStore(SecretStore):
    """The store before the app registry is ready: reads are "not available", writes and removals are refused."""

    label = "the secret store (not available before the app registry is ready)"

    @override
    def read(self, key: str) -> str | None:
        logger.debug("secret %r is not available before the app registry is ready", key)
        return None

    @override
    def write(self, key: str, value: str) -> bool:
        raise SecretStoreError.not_ready(key)

    @override
    def remove(self, key: str) -> bool:
        raise SecretStoreError.not_ready(key)

    @override
    def names(self, prefix: str) -> frozenset[str]:
        return frozenset()

    @override
    def remedy(self, key: str) -> str:
        return f"`t3 teatree secrets set {key}` once the factory is running"


class ResolverStore(SecretStore):
    """The overlay resolver's store: a name it does not hold is absent, and writing or removing one is refused."""

    label = "the overlay secret store"

    @staticmethod
    def _holder(key: str) -> OverlayResolver | NotReady | None:
        """The resolver holding *key*; :data:`NOT_READY` while it cannot be asked; an unreadable registry raises."""
        resolver = overlay_resolver()
        if isinstance(resolver, NotReady):
            return resolver
        return resolver if resolver is not None and resolver.homes(key) else None

    @classmethod
    def _writer_for(cls, key: str) -> OverlayResolver:
        resolver = cls._holder(key)
        if isinstance(resolver, NotReady):
            raise SecretStoreError.not_ready(key)
        if resolver is None:
            raise SecretStoreError.not_held(key)
        return resolver

    @override
    def read(self, key: str) -> str | None:
        resolver = self._holder(key)
        return None if resolver is None or isinstance(resolver, NotReady) else resolver.reveal(key)

    @override
    def write(self, key: str, value: str) -> bool:
        self._writer_for(key).store(key, value)
        return True

    def write_refusal(self, key: str) -> str:
        """Why a write of *key* would not be stored now, asked before a value that cannot be issued twice exists."""
        try:
            return self._writer_for(key).write_refusal(key)
        except SecretStoreError as refused:
            return str(refused)

    @override
    def remove(self, key: str) -> bool:
        return self._writer_for(key).forget(key)

    @override
    def names(self, prefix: str) -> frozenset[str]:
        resolver = self._holder(prefix)
        return frozenset() if resolver is None or isinstance(resolver, NotReady) else resolver.names_under(prefix)

    @override
    def remedy(self, key: str) -> str:
        return f"`t3 teatree secrets set {key}`"


@dataclass(slots=True)
class _StoreSlot:
    active: SecretStore | None = None
    overlay_offer: OverlayStoreOffer | None = None

    def install(self, store: SecretStore | None) -> None:
        self.active = store

    def register_overlay_offer(self, offer: OverlayStoreOffer) -> None:
        self.overlay_offer = offer

    def offered_overlay_resolver(self) -> OverlayResolver | NotReady | None:
        if self.overlay_offer is None:
            msg = "no overlay secret store offer registered; the core app has not been readied"
            raise OverlayStoreUnregisteredError(msg)
        return self.overlay_offer()

    def overlay_resolver(self) -> OverlayResolver | NotReady | None:
        """The one overlay resolver; :data:`NOT_READY` while it cannot be asked; ``None`` when no overlay offers one.

        An overlay registry that cannot be read once the apps are ready raises: a store that cannot be told is never
        replaced by another.
        """
        from django.apps import apps
        from django.core.exceptions import ImproperlyConfigured

        if not apps.models_ready:
            return NOT_READY
        try:
            return self.offered_overlay_resolver()
        except OverlayStoreUnregisteredError:
            return NOT_READY
        except ImproperlyConfigured as exc:
            message = "the overlay registry is unreadable, so the store that holds the factory's secrets is unknown"
            raise SecretStoreError(message) from exc

    @staticmethod
    def ready() -> bool:
        """Whether a read can be answered now; until it can (settings import, overlay discovery) "" is not absence."""
        if isinstance(_store(), NotReadyStore):
            return False
        return not isinstance(overlay_resolver(), NotReady)

    def resolve(self) -> SecretStore:
        """The installed store; else the resolver's store once the apps are ready, uncached before."""
        from django.apps import apps

        if self.active is not None:
            return self.active
        if not apps.models_ready:
            return NotReadyStore()
        self.active = ResolverStore()
        return self.active

    def write_refusal(self, key: str) -> str:
        """Why a write of *key* would not be stored now, empty when it would; asking changes nothing.

        A test's installed store answers by whether it writes at all.
        """
        store = self.resolve()
        if isinstance(store, ResolverStore):
            return store.write_refusal(key)
        return str(SecretStoreError.not_ready(key)) if isinstance(store, NotReadyStore) else ""


_store_slot = _StoreSlot()


def _store() -> SecretStore:
    return _store_slot.resolve()


install_store = _store_slot.install
overlay_resolver = _store_slot.overlay_resolver
secret_store_ready = _store_slot.ready
secret_write_refusal = _store_slot.write_refusal
register_overlay_store_offer = _store_slot.register_overlay_offer


class AccountSourceError(SecretStoreError):
    """The source cannot answer whether a credential is available."""


class AccountListingError(AccountSourceError):
    """The source could not establish which pool may sign."""


class AccountReadError(AccountSourceError):
    """A mounted model credential could not be read."""


INSTANCE_ACCOUNT_OWNER = "instance"


@dataclass(frozen=True, slots=True)
class AccountPool:
    kind: str
    owner: str

    def __post_init__(self) -> None:
        if not self.owner:
            message = "an account has no declared owner"
            raise AccountListingError(message)

    @classmethod
    def for_selection(cls, kind: str, owner: str = "") -> "AccountPool":
        return cls(kind, owner or INSTANCE_ACCOUNT_OWNER)

    @property
    def personal(self) -> bool:
        return self.owner != INSTANCE_ACCOUNT_OWNER


@dataclass(frozen=True, slots=True)
class SourcedAccount:
    entry: str
    pool: AccountPool


type AccountSource = Callable[[str, str], list[SourcedAccount] | None]


@dataclass(slots=True)
class _AccountSourceSlot:
    source: AccountSource | None = None
    enrollment: Callable[[str], bool] | None = None
    instance_entry: Callable[[str, str], bool] | None = None

    def register(self, source: AccountSource) -> None:
        self.source = source

    def register_authority(self, enrollment: Callable[[str], bool], instance_entry: Callable[[str, str], bool]) -> None:
        self.enrollment = enrollment
        self.instance_entry = instance_entry

    def enrolled(self, owner: str) -> bool:
        return self.enrollment is not None and self.enrollment(owner)

    def owns_instance_entry(self, kind: str, entry: str) -> bool:
        return mount_directory() is None or (self.instance_entry is not None and self.instance_entry(kind, entry))

    def accounts(self, kind: str, owner: str = "") -> list[str] | None:
        entries = self.source(kind, owner) if self.source is not None else None
        if entries is None:
            return None
        if any(not isinstance(entry, SourcedAccount) for entry in entries):
            message = "an account listing did not identify its credential pool"
            raise AccountListingError(message)
        pool = AccountPool.for_selection(kind, owner)
        return [entry.entry for entry in entries if entry.pool == pool]


_account_slot = _AccountSourceSlot()
register_account_source = _account_slot.register
register_account_authority = _account_slot.register_authority
account_owner_enrolled = _account_slot.enrolled
instance_credential_entry = _account_slot.owns_instance_entry
sourced_accounts = _account_slot.accounts


@contextmanager
def use_store(store: SecretStore | None) -> Generator[SecretStore | None]:
    previous = _store_slot.active
    install_store(store)
    try:
        yield store
    finally:
        install_store(previous)
