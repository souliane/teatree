"""Which paths the coordinator may not touch: credentials, keys, the pass store, databases, the daemon socket.

One resolver serves the file tools and every path argument of an allowed shell command. A path is checked
as written and after symlink resolution, relative to the directory the session works in, so a link into a
protected place is refused as the place itself. The fixed places are patterns; the places that differ per
installation (the control DB directory, the pass store, the gnupg home, the agent
and daemon sockets) are read from the environment the worker runs in.
"""

import os
import posixpath
import re
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path

from teatree import paths
from teatree.agents.coordinator_limit_rules import SECRET_PATH
from teatree.agents.git_places import GIT_HOOK_PLACE
from teatree.core.account_fingerprint import CLAUDE_HOME_DIR
from teatree.hooks.scanning_off import SCANNING_CONFIG

#: A database file and every journal, wal, shm, partial, backup or compressed variant of it.
_CONTROL_DB = re.compile(r"\.(sqlite3?|db)([-.~][^/]*)?$")
#: Directories that hold credentials or the session's own authority, wherever they sit in a path.
_CREDENTIAL_DIRS = (
    *(".ssh", ".gnupg", ".gnupg-run", ".password-store", ".claude", ".aws", ".azure"),
    *(".kube", ".docker", ".gcloud", ".oci"),
)
#: Directories that are credential stores only under a parent (`.config/gh` holds the forge login).
_CREDENTIAL_SUBDIRS = (
    *(".config/gh", ".config/glab-cli", ".config/gcloud", ".config/git", ".local/share/keyrings"),
    *("run/secrets", "var/run/secrets", ".local/share/teatree/backups"),
)
#: File names that are a credential or point at one, wherever they sit.
_CREDENTIAL_FILES = (
    *(".gitconfig", ".netrc", "_netrc", ".git-credentials", ".pgpass", ".npmrc", ".pypirc", "auth.json"),
    *(".token_seed", "credentials", "credentials.json", ".credentials.json", "hosts.yml", "master.key"),
    *("trustdb.gpg", "token.json", "tokens.json", "secrets.json", "secrets.yml", "secrets.yaml", "secrets.toml"),
)
_CREDENTIAL_SUFFIXES = (".key", ".kbx", ".p12", ".pfx", ".jks", ".kdbx", ".keystore")


def _alternatives(names: tuple[str, ...] | list[str]) -> str:
    return "|".join(re.escape(name) for name in names)


_FIXED = re.compile(
    rf"(^|/)({_alternatives(_CREDENTIAL_DIRS)})(/|$)"
    rf"|(^|/)({_alternatives(_CREDENTIAL_SUBDIRS)})(/|$)"
    rf"|(^|/)({_alternatives(_CREDENTIAL_FILES)})$"
    rf"|({_alternatives(_CREDENTIAL_SUFFIXES)})$"
    r"|(^|/)S\.gpg-agent[\w.]*$|docker\.sock$|^/proc/[^/]+/(environ|mem|cmdline)$"
    r"|(^|/)\.(bashrc|profile|bash_profile|bash_logout|zshrc|zprofile|zshenv)$|(^|/)\.git/hooks(/|$)"
    r"|(^|/)hooks/scripts(/|$)"
    r"|^/etc/(shadow|gshadow|sudoers(\.d)?|ssh/ssh_host_[^/]*_key|ssl/private)(/|$)"
)
#: What makes secret scanning run on a commit or a session, besides git's own hook places: the scanning
#: configuration, the plugin's hook scripts and a project's harness settings.
_SAFETY_HOOK = re.compile(
    rf"(^|/)({_alternatives(sorted(SCANNING_CONFIG))})$|(^|/)hooks/scripts(/|$)"
    rf"|(^|/){re.escape(CLAUDE_HOME_DIR)}/settings(\.local)?\.json$"
)
_HARNESS_SETTINGS = ("settings.json", "settings.local.json")
#: A tool result the harness saved to a file because it was too long to show: the run's own output, no credential.
_SAVED_TOOL_OUTPUT = re.compile(r"/projects/[^/]+/[^/]+/tool-results/[^/]+$")
#: Dot-directories of the home that hold tools or caches and no credential; every other one is protected.
_HOME_DOT_DIRS_READABLE = frozenset({".local", ".config", ".cache", ".agents"})
_HARNESS_DIR_ENV = "CLAUDE_CONFIG_DIR"
_POINTER_ENV = ("PASSWORD_STORE_DIR", "GNUPGHOME", "SSH_AUTH_SOCK", _HARNESS_DIR_ENV)
_PROTECTED = (
    "it names a credential, a key, the pass store, a database, the daemon socket, a shell rc file or a hook script"
)
_OUTSIDE = (
    "a recursive read must start in the work directory, ~/workspace, ~/teatree, /tmp or /var/tmp, "
    "and may not follow links"
)
_ABOVE = "a recursive read from there would reach a protected place"
#: The temp folders a run may write and remove in freely.
SCRATCH_ROOTS = (Path("/") / "tmp", Path("/var") / "tmp", Path(tempfile.gettempdir()))

#: The input keys that carry a path, per file tool; the first one is required.
_PATH_KEYS = {
    "Read": ("file_path",),
    "NotebookRead": ("notebook_path",),
    "Write": ("file_path",),
    "Edit": ("file_path",),
    "MultiEdit": ("file_path",),
    "NotebookEdit": ("notebook_path",),
    "Grep": ("path", "glob"),
    "Glob": ("path", "pattern"),
}
_REQUIRED = frozenset({"Read", "NotebookRead", "Write", "Edit", "MultiEdit", "NotebookEdit"})

PATH_TOOLS = frozenset(_PATH_KEYS)
#: The path tools that write the file they name.
FILE_WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})


def paths_of(tool_name: str, tool_input: Mapping[str, object]) -> list[str] | None:
    """The paths *tool_input* names, or ``None`` when a required one is missing or not text."""
    found: list[str] = []
    for key in _PATH_KEYS[tool_name]:
        value = tool_input.get(key)
        if value is None and not (tool_name in _REQUIRED and key == _PATH_KEYS[tool_name][0]):
            continue
        if not isinstance(value, str):
            return None
        found.append(value)
    return found


_GLOB_CHARS = re.compile(r"[*?\[{]")


def tool_walk_reason(tool_name: str, tool_input: Mapping[str, object], places: "ProtectedPaths") -> str | None:
    """Why a search tool may not walk from where it starts, else ``None``.

    `Grep` reads every file below its path (the work directory when it has none). `Glob` lists names, so it walks
    only through a `**`: its root is the pattern's fixed leading directories, below the path it is given.
    """
    path = tool_input.get("path")
    start = path if isinstance(path, str) and path else "."
    if tool_name == "Grep":
        return places.recursion_reason(start)
    pattern = tool_input.get("pattern")
    if tool_name != "Glob" or not isinstance(pattern, str) or "**" not in pattern:
        return None
    fixed: list[str] = []
    for part in pattern.split("/"):
        if _GLOB_CHARS.search(part):
            break
        fixed.append(part)
    prefix = "/".join(fixed)
    return places.recursion_reason(prefix if posixpath.isabs(prefix) else posixpath.join(start, prefix or "."))


class ProtectedPaths:
    """Decides whether a path word names a protected place; ``reason`` is ``None`` for an ordinary one."""

    def __init__(
        self,
        *,
        workdir: Path,
        home: Path,
        places: Iterable[Path] = (),
        roots: Iterable[Path] | None = None,
        saved_output_dirs: Iterable[Path] | None = None,
    ) -> None:
        self.workdir = workdir
        self.home = home
        #: Only an admin's run reads the tool results the harness saved (``None`` here); they may hold another run's.
        self.own_output_readable = saved_output_dirs is not None
        named_dirs = (home / CLAUDE_HOME_DIR, *(saved_output_dirs or ()))
        spellings = (spelled for named in named_dirs for spelled in (named, Path(os.path.realpath(named))))
        self.harness_dirs = tuple(dict.fromkeys(str(spelled) for spelled in spellings))
        self.places = tuple(str(place) for place in places if _is_distinct_place(place, workdir, home))
        named = (workdir, home / "workspace", home / "teatree", *SCRATCH_ROOTS) if roots is None else roots
        self.roots = tuple(
            dict.fromkeys(str(root) for place in named for root in (place, Path(os.path.realpath(place))))
        )

    @classmethod
    def from_environment(
        cls, env: Mapping[str, str] | None = None, *, own_output_readable: bool = False
    ) -> "ProtectedPaths":
        source = os.environ if env is None else env
        places = [paths.control_db_dir(source), *(Path(source[name]) for name in _POINTER_ENV if source.get(name))]
        places.extend(_socket_places(source))
        home = Path(source.get("HOME") or Path.home())
        harness = [Path(source[_HARNESS_DIR_ENV])] if source.get(_HARNESS_DIR_ENV) else []
        return cls(
            workdir=paths.DATA_DIR / "coordinator",
            home=home,
            places=places,
            saved_output_dirs=harness if own_output_readable else None,
        )

    def reason(self, word: str, base: Path | None = None) -> str | None:
        """Why *word* may not be touched, else ``None``; ``rev:path`` forms are checked on both sides."""
        for part in dict.fromkeys([word, *word.split(":")]):
            if part and self._protected(part, base or self.workdir):
                return _PROTECTED
        return None

    def is_safety_hook(self, word: str, base: Path | None = None) -> bool:
        """Whether *word* names a hook that runs the secret scan, or the harness settings that register one."""
        lexical = self._normal(word, base or self.workdir)
        candidates = dict.fromkeys([lexical, os.path.realpath(lexical)])
        settings = {f"{directory.rstrip('/')}/{name}" for directory in self.harness_dirs for name in _HARNESS_SETTINGS}
        return any(
            GIT_HOOK_PLACE.search(candidate) or _SAFETY_HOOK.search(candidate) or candidate in settings
            for candidate in candidates
        )

    def recursion_reason(self, word: str, base: Path | None = None) -> str | None:
        """Why a command that walks the tree below *word* may not run, else ``None``.

        The root must lie, as written and after links, in an allowed root and must not contain a protected place:
        a reader rooted above a protected directory reaches it without ever naming it.
        """
        here = base or self.workdir
        if protected := self.reason(word, here):
            return protected
        lexical = self._normal(word, here)
        for candidate in dict.fromkeys([lexical, os.path.realpath(lexical)]):
            if not any(_within(candidate, root) for root in self.roots):
                return _OUTSIDE
            if any(_within(place, candidate) for place in self.places):
                return _ABOVE
        return None

    def is_dir(self, word: str, base: Path | None = None) -> bool:
        return Path(os.path.realpath(self._normal(word, base or self.workdir))).is_dir()

    def checker(self, base: Path | None = None) -> "PathChecker":
        return PathChecker(self, base or self.workdir)

    def resolve(self, word: str, base: Path | None = None) -> Path:
        return Path(self._normal(word, base or self.workdir))

    def _normal(self, word: str, base: Path) -> str:
        expanded = str(self.home) + word[1:] if word == "~" or word.startswith("~/") else word
        return posixpath.normpath(expanded if posixpath.isabs(expanded) else posixpath.join(str(base), expanded))

    def _protected(self, word: str, base: Path) -> bool:
        lexical = self._normal(word, base)
        real = os.path.realpath(lexical)
        return any(self._place(candidate) for candidate in dict.fromkeys([word, lexical, real]))

    def _saved_tool_output(self, candidate: str) -> bool:
        path = self._normal(candidate, self.workdir)
        inside = any(path.startswith(f"{directory.rstrip('/')}/projects/") for directory in self.harness_dirs)
        return inside and _SAVED_TOOL_OUTPUT.search(path) is not None

    def _home_dot_dir(self, candidate: str) -> bool:
        """Whether *candidate* is a dot-directory of the home that is not known to be free of credentials."""
        parts = Path(candidate).parts
        home = self.home.parts
        if parts[: len(home)] != home or len(parts) == len(home):
            return False
        first = parts[len(home)]
        return first.startswith(".") and first not in _HOME_DOT_DIRS_READABLE

    def _place(self, candidate: str) -> bool:
        if self.own_output_readable and self._saved_tool_output(candidate):
            return False
        if SECRET_PATH.search(candidate) or _CONTROL_DB.search(candidate) or _FIXED.search(candidate):
            return True
        if self._home_dot_dir(candidate):
            return True
        return any(candidate == place or candidate.startswith(place.rstrip("/") + "/") for place in self.places)


def _within(candidate: str, root: str) -> bool:
    return candidate == root or candidate.startswith(root.rstrip("/") + "/")


class PathChecker:
    """The path rules bound to the directory a command runs in: call it for a path, ``root`` for a walk."""

    def __init__(self, protected: ProtectedPaths, base: Path) -> None:
        self._protected = protected
        self.base = base

    def __call__(self, word: str) -> str | None:
        return self._protected.reason(word, self.base)

    def root(self, word: str = ".") -> str | None:
        return self._protected.recursion_reason(word, self.base)

    def is_dir(self, word: str) -> bool:
        return self._protected.is_dir(word, self.base)

    def under(self, word: str) -> "PathChecker":
        return PathChecker(self._protected, self._protected.resolve(word, self.base))


def _is_distinct_place(place: Path, workdir: Path, home: Path) -> bool:
    """A place that contains the session's own working directory or home is a misconfiguration, not a secret."""
    return bool(str(place)) and len(place.parts) > 1 and not (workdir.is_relative_to(place) or home == place)


def _socket_places(source: Mapping[str, str]) -> list[Path]:
    places: list[Path] = []
    host = source.get("DOCKER_HOST", "")
    if host.startswith("unix://"):
        places.append(Path(host.removeprefix("unix://")))
    return places
