"""One bare copy of each repository, kept in the account's own state folder and filled from a checkout by commit id.

The copy's configuration file holds only keys any repository may set; what the factory fixes for it (:data:`SETTINGS`)
is given on git's command line, which no file outranks, and the file, ``HEAD`` and the layout are read back before
each use. A copy that differs is made again: everything in it is filled again by commit id.

A fill asks the checkout's repository (:class:`Source`) for one commit id over the file transport, in an environment
built from nothing, so the git serving it reads no account configuration. The source is read before the transfer and
after it, the received objects pass fsck, and the ref is kept only when it names exactly that commit. A fill stopped
by a cap, or whose source changed meanwhile, leaves no copy behind; one that received no such commit leaves no ref.
"""

import fcntl
import hashlib
import logging
import os
import re
import secrets
import shutil
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from teatree.utils.git_containment import keying
from teatree.utils.git_containment.mirror_source import Source, promisor_packs
from teatree.utils.git_containment.process import NOWHERE, Done, StoppedError, Watch, run_git, run_watched
from teatree.utils.git_containment.repository import DEFAULT_HELPER_KEY, Contained, as_options, trusted_git
from teatree.utils.git_containment.state_folder import StateFolderError, own_state_folder, state_folder

logger = logging.getLogger(__name__)

MIRRORS_DIR: Final = "git-mirrors"
FILLED_REFS: Final = "refs/filled/"
COPY_SUFFIX: Final = ".git"
LOCK_SUFFIX: Final = ".lock"
STAGING: Final = ".staging-"
DISCARDED: Final = ".discarded-"
CONFIG_TEXT: Final = "[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = true\n"
HEAD_TEXT: Final = "ref: refs/heads/main\n"
LAYOUT: Final = frozenset({"HEAD", "config", "objects", "refs", "packed-refs"})
REQUIRED: Final = ("HEAD", "config", "objects", "refs")
OBJECTS_INFO: Final = frozenset({"packs"})
INIT: Final = ("init", "--quiet", "--bare", "--template=")
FILL: Final = (
    "fetch",
    "--quiet",
    "--no-tags",
    "--no-recurse-submodules",
    "--no-write-fetch-head",
    "--no-auto-gc",
    "--no-auto-maintenance",
    "--no-write-commit-graph",
)
#: What every git in a copy runs with, whoever starts it: nothing in the copy's own file outranks it.
SETTINGS: Final[tuple[tuple[str, str], ...]] = (
    ("protocol.allow", "never"),
    ("protocol.https.allow", "always"),
    ("protocol.version", "2"),
    ("transfer.fsckObjects", "true"),
    ("transfer.unpackLimit", "1"),
    ("transfer.bundleURI", "false"),
    ("fetch.bundleURI", ""),
    ("fetch.uriProtocols", ""),
    ("fetch.writeCommitGraph", "false"),
    ("gc.auto", "0"),
    ("maintenance.auto", "false"),
)
#: Only a fill reads a local repository, and only from the one directory it names.
FILL_SETTINGS: Final = (("protocol.file.allow", "always"),)
ENVIRONMENT: Final = {"GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
COMMIT_ID: Final = re.compile(r"[0-9a-f]{40}")
ENTRY = re.compile(r"(?P<key>[A-Za-z0-9._-]+-[0-9a-f]{16})(?P<kind>\.git(\.(staging|discarded)-[0-9a-f]{16})?|\.lock)")
READ_SECONDS: Final = 60.0
LONGEST_NAME: Final = 200
LOCK_POLL_SECONDS: Final = 0.05
UNFINISHED_PACK: Final = "tmp_"


class MirrorRefusalError(RuntimeError):
    """The copy could not be established, kept or filled as asked."""


@dataclass(frozen=True, slots=True)
class Limits:
    fill_seconds: float = 900.0
    received_bytes: int = 4 * 1024**3
    lock_seconds: float = 900.0


DEFAULT_LIMITS: Final = Limits()
#: A copy no fill or push has used for a week is swept: the next push fills it again.
IDLE_SECONDS: Final = 7 * 24 * 3600.0


def _settings(pairs: Sequence[tuple[str, str]]) -> list[str]:
    return as_options(f"{key}={value}" for key, value in pairs)


class MirrorRoot:
    """Where the copies live: the account's own state folder, outside every directory runs write."""

    def __init__(self, path: Path) -> None:
        self.path = path

    @staticmethod
    def lexical(env: Mapping[str, str] | None = None) -> Path | None:
        return state_folder(MIRRORS_DIR, env)

    @classmethod
    def establish(cls, env: Mapping[str, str] | None = None) -> "MirrorRoot":
        """The root, made when missing; refused unless every folder below the home is the account's own and private."""
        try:
            return cls(own_state_folder(MIRRORS_DIR, env))
        except StateFolderError as exc:
            msg = f"no repository copy is kept: {exc}"
            raise MirrorRefusalError(msg) from exc

    @classmethod
    def pins(cls, global_options: Sequence[str], cwd: str | Path | None) -> list[str] | None:
        """:data:`SETTINGS` as ``-c`` pairs when the git's repository lies in a copy, else ``None``; reads no git."""
        root = cls.lexical()
        if root is None:
            return None
        try:
            base = Path(cwd) if cwd is not None else Path.cwd()
            git_dir = None
            for index, word in enumerate(global_options):
                value = global_options[index + 1] if index + 1 < len(global_options) else ""
                if word == "-C":
                    base /= value
                elif word == "--git-dir":
                    git_dir = value
                elif word.startswith("--git-dir="):
                    git_dir = word.partition("=")[2]
            repository = (base / git_dir if git_dir else base).resolve()
            inside = keying.within(repository, root.resolve())
        except (OSError, RuntimeError):
            return None
        return _settings(SETTINGS) if inside else None

    def sweep(self, idle_seconds: float) -> list[str]:
        """Remove each copy last filled more than *idle_seconds* ago, and what interrupted work left; the names."""
        removed: list[str] = []
        for entry in sorted(_names_in(self.path)):
            if not (found := ENTRY.fullmatch(entry)) or found["kind"] == LOCK_SUFFIX:
                continue
            lock = _KeyLock(self, found["key"])
            leftover = found["kind"] != COPY_SUFFIX
            if not (leftover or lock.idle(idle_seconds)):
                continue
            with lock.held(0.0) as taken:
                # a fill may have finished between the first look and the lock
                if taken and (leftover or lock.idle(idle_seconds)):
                    _remove(self.path / entry)
                    removed.append(entry)
        return removed


def _names_in(folder: Path) -> set[str]:
    return {entry.name for entry in folder.iterdir()} if folder.is_dir() and not folder.is_symlink() else set()


def _remove(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path)


class _KeyLock:
    """One writer at a time per copy: an advisory lock on a file beside it, whose time is the copy's last fill."""

    def __init__(self, root: MirrorRoot, key: str) -> None:
        self.path = root.path / f"{key}{LOCK_SUFFIX}"

    def idle(self, seconds: float) -> bool:
        try:
            last = os.lstat(self.path).st_mtime
        except FileNotFoundError:
            return True
        return time.time() - last > seconds

    def used(self) -> None:
        os.utime(self.path)

    @contextmanager
    def held(self, wait_seconds: float, *, shared: bool = False) -> Iterator[bool]:
        descriptor = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        try:
            deadline = time.monotonic() + wait_seconds
            while True:
                try:
                    fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        yield False
                        return
                    time.sleep(LOCK_POLL_SECONDS)
            yield True
        finally:
            os.close(descriptor)


class Mirror:
    """One repository's copy: made with its fixed layout, read back before each use, filled by commit id."""

    def __init__(self, root: MirrorRoot, repository: str, limits: Limits = DEFAULT_LIMITS) -> None:
        if not repository or len(repository) > LONGEST_NAME or any(char in repository for char in "\0\n"):
            msg = f"{repository!r} does not name a repository"
            raise MirrorRefusalError(msg)
        if (real := trusted_git()) is None:
            msg = "no git on the trusted path, so no repository copy is kept"
            raise MirrorRefusalError(msg)
        self.root, self.limits, self._real = root, limits, real
        self.key = self.key_of(repository)
        self.path = root.path / f"{self.key}{COPY_SUFFIX}"
        self._lock = _KeyLock(root, self.key)
        self._env = {
            **Contained.base_environment(Path(NOWHERE)),
            **Contained.environment(None),
            **ENVIRONMENT,
            "HOME": str(root.path),
            "LC_ALL": "C",
        }

    @staticmethod
    def key_of(repository: str) -> str:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", repository).strip("-.")[:48] or "repository"
        return f"{slug}-{hashlib.sha256(repository.encode()).hexdigest()[:16]}"

    @contextmanager
    def filled(self, checkout: Path, commit: str) -> Iterator[str]:
        """The ref naming *commit*, fetched from *checkout* unless held; no other fill or sweep runs in the block."""
        if not COMMIT_ID.fullmatch(commit):
            msg = f"{commit!r} is not a full commit id"
            raise MirrorRefusalError(msg)
        ref = f"{FILLED_REFS}{commit}"
        with self._lock.held(self.limits.lock_seconds) as taken:
            if not taken:
                msg = f"another fill of {self.path} still runs"
                raise MirrorRefusalError(msg)
            self._ensure()
            if not self._names(ref, commit):
                self._transfer(checkout, commit, ref)
            self._lock.used()
            yield ref

    @contextmanager
    def used(self) -> Iterator[Path]:
        """The copy, for gits that read it or fetch into it; fills, discards and sweeps wait until the block ends."""
        if not os.path.lexists(self.path) or self.differences(self.path):
            with self._lock.held(self.limits.lock_seconds) as taken:
                if not taken:
                    msg = f"another fill of {self.path} still runs"
                    raise MirrorRefusalError(msg)
                self._ensure()
        with self._lock.held(self.limits.lock_seconds, shared=True) as taken:
            if not taken:
                msg = f"a fill of {self.path} still runs"
                raise MirrorRefusalError(msg)
            if differences := self.differences(self.path):
                msg = f"the copy at {self.path} changed before use: {', '.join(differences)}"
                raise MirrorRefusalError(msg)
            self._lock.used()
            yield self.path

    def fill(self, checkout: Path, commit: str) -> str:
        """Like :meth:`filled`, for a caller that does not use the copy straight away."""
        with self.filled(checkout, commit) as ref:
            return ref

    def _transfer(self, checkout: Path, commit: str, ref: str) -> None:
        source = Source.of(self._real, checkout, self._env, self.root.path)
        if isinstance(source, str):
            raise MirrorRefusalError(source)
        if reason := source.refusal(self._real, self._env):
            raise MirrorRefusalError(reason)
        baseline = self._pack_bytes()
        try:
            done = self._fetch(source, commit, baseline)
        except (TimeoutError, StoppedError) as exc:
            self._discard()
            raise MirrorRefusalError(self._stopped(exc)) from exc
        if reason := source.refusal(self._real, self._env):
            self._discard()
            raise MirrorRefusalError(reason)
        if reason := self._unnamed(done, ref, commit, source):
            self._forget(ref)
            raise MirrorRefusalError(reason)

    def _stopped(self, exc: BaseException) -> str:
        if isinstance(exc, StoppedError):
            return f"the fill of {self.path} received more than {self.limits.received_bytes} bytes and was stopped"
        return f"the fill of {self.path} took longer than {self.limits.fill_seconds} seconds and was stopped"

    def _unnamed(self, done: Done, ref: str, commit: str, source: Source) -> str:
        if done.returncode:
            return f"the fill of {self.path} failed: {os.fsdecode(done.stderr).strip()[-500:]}"
        return "" if self._names(ref, commit) else f"{commit} is not a commit of {source.common}"

    def _forget(self, ref: str) -> None:
        """Drop *ref* and the packs an unfinished transfer left; what the copy held before stays."""
        self._git("update-ref", "-d", ref)
        pack = self.path / "objects" / "pack"
        for name in _names_in(pack):
            if name.startswith(UNFINISHED_PACK):
                (pack / name).unlink(missing_ok=True)

    def _fetch(self, source: Source, commit: str, baseline: int) -> Done:
        def over() -> bool:
            return self._pack_bytes() - baseline > self.limits.received_bytes

        refspec = f"{commit}:{FILLED_REFS}{commit}"
        done = run_watched(
            self._real,
            self._options(self.path, FILL_SETTINGS),
            *FILL,
            str(source.common),
            refspec,
            env=self._env,
            watch=Watch(self.limits.fill_seconds, over),
        )
        if over():
            raise StoppedError
        return done

    def _options(self, git_dir: Path, extra: Sequence[tuple[str, str]] = ()) -> list[str]:
        return [
            "-C",
            str(self.root.path),
            "--git-dir",
            str(git_dir),
            *Contained.options(()),
            *_settings((*SETTINGS, *extra)),
            *as_options([f"{DEFAULT_HELPER_KEY}="]),
        ]

    def _git(self, *command: str) -> Done:
        return run_git(self._real, self._options(self.path), *command, env=self._env, timeout=READ_SECONDS)

    def _names(self, ref: str, commit: str) -> bool:
        named = self._git("rev-parse", "--verify", "--quiet", ref)
        kind = self._git("cat-file", "-t", commit)
        return named.stdout.strip() == commit.encode() and kind.returncode == 0 and kind.stdout.strip() == b"commit"

    def _pack_bytes(self) -> int:
        try:
            entries = list(os.scandir(self.path / "objects" / "pack"))
        except FileNotFoundError:
            return 0
        total = 0
        for entry in entries:
            with suppress(FileNotFoundError):
                if entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
        return total

    def _ensure(self) -> None:
        if not os.path.lexists(self.path):
            self._create()
        elif differences := self.differences(self.path):
            logger.warning("The copy at %s differs from its layout (%s): it is made again", self.path, differences)
            self._discard()
            self._create()

    def _create(self) -> None:
        staging = self.root.path / f"{self.key}{COPY_SUFFIX}{STAGING}{secrets.token_hex(8)}"
        options = ["-C", str(self.root.path), *Contained.options(())]
        made = run_git(self._real, options, *INIT, str(staging), env=self._env, timeout=READ_SECONDS)
        if made.returncode == 0:
            (staging / "config").write_text(CONFIG_TEXT, encoding="utf-8")
            (staging / "HEAD").write_text(HEAD_TEXT, encoding="utf-8")
        if made.returncode or (differences := self.differences(staging)):
            _remove(staging)
            msg = f"a copy could not be made at {staging}: {os.fsdecode(made.stderr).strip() or differences}"
            raise MirrorRefusalError(msg)
        staging.rename(self.path)

    def _discard(self) -> None:
        if os.path.lexists(self.path):
            aside = self.root.path / f"{self.key}{COPY_SUFFIX}{DISCARDED}{secrets.token_hex(8)}"
            self.path.rename(aside)
            _remove(aside)

    @staticmethod
    def differences(path: Path) -> list[str]:
        """How *path* departs from a copy's fixed layout; empty when it matches."""
        if path.is_symlink() or not path.is_dir():
            return ["not a folder"]
        names = _names_in(path)
        found = [*sorted(names - LAYOUT), *(f"no {name}" for name in REQUIRED if name not in names)]
        for name, text in (("config", CONFIG_TEXT), ("HEAD", HEAD_TEXT)):
            file = path / name
            if name in names and (file.is_symlink() or not file.is_file() or file.read_bytes() != text.encode()):
                found.append(f"{name} changed")
        folders = ("objects", "refs", "objects/pack", "objects/info")
        found += [
            f"{name} is not a folder" for name in folders if (path / name).is_symlink() or not (path / name).is_dir()
        ]
        found += [f"objects/info/{name}" for name in sorted(_names_in(path / "objects" / "info") - OBJECTS_INFO)]
        return [*found, *promisor_packs(path)]
