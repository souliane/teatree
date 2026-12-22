"""A contained git's configuration read again once it exits, and a checkout whose keys grew kept from every later git.

The neutralising settings are chosen from what the checkout set when it was read. A key added between that read and
the git's own (a driver, a URL-keyed setting) is outside them, so it is caught after the fact: the git's caller stops
with :class:`ConfigDriftError`, and the checkout is quarantined in the account's own state folder, which no run writes.
"""

import hashlib
import logging
import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, Final

from teatree.utils.git_containment.keying import STATE_PARTS
from teatree.utils.git_containment.repository import (
    INERT,
    SUBMODULE_WORKTREE_KEY,
    TRUSTED_PATH,
    GuardRefusalError,
    file_entries,
    git_directories,
    refusal,
    repository_entries,
    submodule_entries,
    trusted_git,
)
from teatree.utils.git_containment.state_folder import make_private

logger = logging.getLogger(__name__)

QUARANTINE_PARTS: Final = (*STATE_PARTS, "git-quarantine")
ADDED_OPENING: Final = "added while a contained git ran: "
#: These read and write configuration but start nothing a configuration names, so a key they add is the caller's.
WRITES_ITS_OWN_KEYS: Final = frozenset({"config"})


class ConfigDriftError(RuntimeError):
    """A checkout's configuration gained keys while a contained git ran there; nothing after it may run as planned."""


class Quarantine:
    """The checkouts whose configuration grew under a contained git, one record per common git directory."""

    #: The owner's alarm the overlay registers at app-ready, so this leaf imports none: it gets the record we built
    #: and how many keys appeared, never text the checkout wrote.
    alarm: ClassVar[Callable[[Path, int], None] | None] = None

    @staticmethod
    def directory(env: Mapping[str, str] | None = None) -> Path:
        home = (os.environ if env is None else env).get("HOME") or str(Path.home())
        return Path(home).joinpath(*QUARANTINE_PARTS)

    @classmethod
    def _record(cls, common: Path) -> Path:
        return cls.directory() / hashlib.sha256(os.fsencode(common)).hexdigest()

    @classmethod
    def holds(cls, common: Path) -> str | None:
        record = cls._record(common)
        if not record.is_file():
            return None
        return f"{common} is quarantined ({record}): {record.read_text(encoding='utf-8').strip()}"

    @classmethod
    def enter(cls, common: Path, names: Iterable[str]) -> Path:
        record = cls._record(common)
        make_private(record.parent)
        record.write_text(f"{common}\n{ADDED_OPENING}{', '.join(sorted(names))}\n", encoding="utf-8")
        return record

    @classmethod
    def raised(cls, record: Path, added: int) -> None:
        """Tell the owner; an alarm that cannot be sent is logged and never stops the caller."""
        if cls.alarm is None:
            return
        try:
            cls.alarm(record, added)
        except Exception:
            logger.exception("The quarantine of %s could not be reported to the owner", record)

    @classmethod
    def records(cls) -> list[str]:
        """Each record: the checkout's common git directory, then the keys that appeared under a contained git."""
        directory = cls.directory()
        files = sorted(path for path in directory.iterdir() if path.is_file()) if directory.is_dir() else []
        return [path.read_text(encoding="utf-8").strip() for path in files]

    @classmethod
    def clear(cls, common: Path) -> str:
        """``""`` once *common*'s record is gone, else why it stays: no record, or its cause still in the checkout."""
        record = cls._record(common)
        if not record.is_file():
            return f"{common} holds no quarantine record"
        if cause := cls._cause(common, record.read_text(encoding="utf-8")):
            return cause
        record.unlink()
        return ""

    @staticmethod
    def _cause(common: Path, recorded: str) -> str:
        real = trusted_git()
        if real is None:
            return f"no git on {TRUSTED_PATH} can read {common}, so its quarantine stays"
        options = ["-C", str(common.parent)] if common.name == ".git" else ["--git-dir", str(common)]
        try:
            entries = [*repository_entries(real, options, os.environ), *submodule_entries(real, options, os.environ)]
        except GuardRefusalError as exc:
            return f"{common} cannot be read, so its quarantine stays: {exc}"
        if reason := refusal(entries):
            return f"{common} still holds a key outside the allowlist: {reason}"
        added = recorded.partition(ADDED_OPENING)[2].split(", ")
        present = sorted({name.lower() for name, _value in entries} & {name.strip().lower() for name in added})
        return f"{common} still holds {', '.join(present)}" if present else ""


def _added(before: Iterable[tuple[str, str]], after: Iterable[tuple[str, str]], *, submodule: bool) -> set[str]:
    known = {name.lower() for name, _value in before}
    return {
        name
        for name, _value in after
        if name.lower() not in known
        and not INERT.match(name)
        and not (submodule and SUBMODULE_WORKTREE_KEY.match(name))
    }


@dataclass(frozen=True, slots=True)
class Snapshot:
    """What a contained git's neutralising settings were chosen from, for the read once it exits."""

    real: str
    options: Sequence[str]
    env: Mapping[str, str]
    repository: Sequence[tuple[str, str]]
    submodules: Sequence[tuple[str, str]]
    #: The copy git read instead of the checkout's file; a process git started writes its keys there.
    judged: Path | None = None

    def added_keys(self) -> set[str]:
        try:
            repository = repository_entries(self.real, self.options, self.env)
            submodules = submodule_entries(self.real, self.options, self.env)
            if self.judged is not None:
                repository = [*repository, *file_entries(self.real, self.judged, self.env)]
        except GuardRefusalError as exc:
            return {f"<unreadable: {exc}>"}
        return _added(self.repository, repository, submodule=False) | _added(
            self.submodules, submodules, submodule=True
        )

    def settle(self) -> None:
        if not (added := self.added_keys()):
            return
        directories = git_directories(self.real, self.options, self.env)
        record = Quarantine.enter(directories[1], added) if directories is not None else None
        if record is not None:
            Quarantine.raised(record, len(added))
        logger.critical(
            "git configuration changed while a contained git ran; checkout quarantined at %s: %r",
            record,
            sorted(added),
        )
        msg = f"the checkout's git configuration gained {sorted(added)!r} while git ran; quarantined: {record}"
        raise ConfigDriftError(msg)

    def settler(self, verb: str | None) -> Callable[[], None]:
        return (lambda: None) if verb in WRITES_ITS_OWN_KEYS else self.settle
