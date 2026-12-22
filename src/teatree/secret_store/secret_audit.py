"""What is wrong with the secret labels on this venue, from the registry and from names alone; no value is opened.

The mounted Secret Manager files are listed by name. Secret Manager itself is judged only
when a mount or an export file names what it holds.
"""

import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from teatree.secret_store.secret_registry import (
    MAP_CONTAINERS,
    REGISTRY,
    AdminRole,
    Scope,
    SecretLabel,
    SecretStore,
    Store,
    belongs_on,
    secret_ids,
)
from teatree.secret_store.user_secret_ids import is_user_pattern_instance
from teatree.utils.mounted_secrets import mount_directory

_EXPORTED_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/<>-]*")
_NONE = "-"


class Status(StrEnum):
    USED = "used"
    UNUSED = "unused"
    MISSING = "missing"
    DUPLICATE = "duplicate-by-secret-id"
    UNMAPPED = "unmapped"


class ExportRefusedError(ValueError):
    @classmethod
    def not_an_id(cls, path: Path, line: int) -> "ExportRefusedError":
        return cls(f"{path}: line {line} is not a secret id; the file holds one id a line and nothing else")

    @classmethod
    def unreadable(cls, path: Path) -> "ExportRefusedError":
        return cls(f"{path} could not be read")


def read_export(path: Path) -> frozenset[str]:
    """The Secret Manager ids a labels-only export names, one a line; a line of any other shape refuses the file."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise ExportRefusedError.unreadable(path) from exc
    ids = set()
    for number, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if not _EXPORTED_ID.fullmatch(line):
            raise ExportRefusedError.not_an_id(path, number)
        ids.add(line)
    return frozenset(ids)


def _mounted_names() -> frozenset[str] | None:
    directory = mount_directory()
    if directory is None:
        return None
    try:
        return frozenset(entry.name for entry in directory.iterdir() if not entry.name.startswith("."))
    except OSError:
        return None


@dataclass(frozen=True, slots=True)
class Venue:
    secret_store: SecretStore
    mounted: frozenset[str] | None = None
    exported: frozenset[str] | None = None

    @classmethod
    def read(cls, export: Path | None = None, secret_store: SecretStore | None = None) -> "Venue":
        mounted = _mounted_names()
        exported = None if export is None else read_export(export)
        listed_as_cluster = mounted is not None or exported is not None
        return cls(
            secret_store or (SecretStore.CLUSTER if listed_as_cluster else SecretStore.HOST),
            mounted=mounted,
            exported=exported,
        )

    @property
    def deployed(self) -> bool:
        return self.mounted is not None

    @property
    def listed(self) -> dict[str, bool]:
        return {
            "mounted": self.mounted is not None,
            "exported": self.exported is not None,
        }

    @property
    def id_listings(self) -> list[frozenset[str]]:
        return [names for names in (self.mounted, self.exported) if names is not None]

    def applies(self, scope: Scope) -> bool:
        return belongs_on(scope, deployed=self.deployed)


@dataclass(frozen=True, slots=True)
class Row:
    label: str
    secret_id: str
    store: str
    scope: str
    lifetime: str
    statuses: tuple[Status, ...]
    seen: tuple[str, ...]
    replaced_by: str = ""
    removal_condition: str = ""

    @property
    def findings(self) -> tuple[Status, ...]:
        return tuple(status for status in self.statuses if status is not Status.USED)


def _missing(secret: SecretLabel, secret_id: str, venue: Venue) -> bool:
    if not venue.applies(secret.scope):
        return False
    if secret_id:
        listings = venue.id_listings
        return bool(listings) and not any(_holds(names, secret_id) for names in listings)
    return venue.deployed and not secret.is_pattern


def _holds(names: frozenset[str], secret_id: str) -> bool:
    return secret_id in names or any(is_user_pattern_instance(secret_id, name) for name in names)


def _seen(secret_id: str, venue: Venue) -> tuple[str, ...]:
    sources = (
        (_holds(venue.mounted or frozenset(), secret_id), lambda: "mount"),
        (_holds(venue.exported or frozenset(), secret_id), lambda: "export"),
    )
    return tuple(describe() for present, describe in sources if present)


def _registered(secret: SecretLabel, venue: Venue, *, shared: bool) -> Row:
    secret_id = secret.ids.on(venue.secret_store)
    provisioned_by_hand = secret.store is Store.ENTRY and secret.admin_role is not AdminRole.FACTORY
    checks = (
        (Status.MISSING, _missing(secret, secret_id, venue)),
        (Status.DUPLICATE, shared),
        (Status.UNMAPPED, provisioned_by_hand and not secret_id and not secret.is_pattern),
    )
    findings = tuple(status for status, holds in checks if holds)
    return Row(
        secret.label,
        secret_id,
        secret.store.value,
        secret.scope.value,
        secret.lifetime.value,
        findings or (Status.USED,),
        _seen(secret_id, venue),
        secret.replaced_by,
        secret.removal_condition.value if secret.removal_condition is not None else "",
    )


def _unregistered(venue: Venue) -> Iterator[Row]:
    listed = dict.fromkeys(venue.exported or (), "export")
    listed.update(dict.fromkeys(venue.mounted or (), "mount"))
    known = secret_ids(venue.secret_store)
    for name in sorted(listed.keys() - known):
        if any(is_user_pattern_instance(pattern, name) for pattern in known):
            continue
        yield Row(name, name, Store.READ_BY_ID.value, "", "", (Status.UNUSED,), (listed[name],))


def audit(venue: Venue) -> list[Row]:
    readers = Counter(secret_id for secret in REGISTRY if (secret_id := secret.ids.on(venue.secret_store)))

    def shared(secret: SecretLabel) -> bool:
        secret_id = secret.ids.on(venue.secret_store)
        return readers[secret_id] > 1 and secret_id not in MAP_CONTAINERS

    return [*(_registered(secret, venue, shared=shared(secret)) for secret in REGISTRY), *_unregistered(venue)]


def render(rows: list[Row], venue: Venue) -> str:
    cells = [
        ("LABEL", "STORE", "SCOPE", "LIFETIME", "STATUS", "SEEN"),
        *(
            (
                row.label,
                row.store,
                row.scope or _NONE,
                row.lifetime or _NONE,
                ",".join(row.statuses),
                ", ".join(row.seen) or _NONE,
            )
            for row in rows
        ),
    ]
    widths = [max(len(line[column]) for line in cells) for column in range(len(cells[0]))]
    table = ["  ".join(cell.ljust(width) for cell, width in zip(line, widths, strict=True)).rstrip() for line in cells]
    listed = ", ".join(name for name, was in venue.listed.items() if was)
    unlisted = ", ".join(name for name, was in venue.listed.items() if not was) or "nothing"
    findings = sum(bool(row.findings) for row in rows)
    footer = (
        f"audited the {venue.secret_store} secret store; listed: {listed}; not listed: {unlisted}; "
        f"{findings} of {len(rows)} labels have a finding"
    )
    return "\n".join([*table, footer])
