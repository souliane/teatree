"""What a repository's own configuration may set, how it is read, and the settings that neutralise the rest."""

import os
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Final

from teatree.utils.git_containment.process import NOWHERE, read_git, run_git

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
TRUSTED_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
NO_PAGER = "cat"

FORCED: tuple[tuple[str, str], ...] = (
    ("core.hooksPath", NOWHERE),
    ("core.fsmonitor", "false"),
    ("core.attributesFile", NOWHERE),
    ("core.sshCommand", "ssh"),
    ("core.askPass", ""),
    ("core.gitProxy", "none"),
    ("core.alternateRefsCommand", "true"),
    ("core.editor", "true"),
    ("core.pager", NO_PAGER),
    ("sequence.editor", "true"),
    ("gpg.program", "gpg"),
    ("gpg.openpgp.program", "gpg"),
    ("gpg.x509.program", "gpgsm"),
    ("gpg.ssh.program", "ssh-keygen"),
    ("gpg.ssh.defaultKeyCommand", "true"),
    ("protocol.ext.allow", "never"),
    ("submodule.recurse", "false"),
    ("diff.submodule", "short"),
    ("status.submoduleSummary", "false"),
    ("fetch.recurseSubmodules", "false"),
    ("push.recurseSubmodules", "no"),
)
NAMED_BY_THE_REPOSITORY: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), neutral)
    for pattern, neutral in (
        (r"^filter\..+\.(clean|smudge|process)$", ""),
        (r"^filter\..+\.required$", "false"),
        (r"^diff\..+\.textconv$", "/usr/bin/cat"),
        (r"^diff\..+\.command$", ""),
        (r"^merge\..+\.driver$", ""),
        (r"^trailer\..+\.(cmd|command)$", ""),
        (r"^remote\..+\.(vcs|proxy)$", ""),
        (r"^http\.(.+\.)?(proxy|extraheader)$", ""),
        (r"^http\.(.+\.)?(sslverify|proxysslverify)$", "true"),
        (r"^submodule\..+\.update$", "checkout"),
    )
)
# every other key a repository sets is refused: these run nothing and name no program or path
INERT = re.compile(
    r"^(core\.(repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|symlinks|precomposeunicode)"
    r"|extensions\.worktreeconfig|remote\..+\.(url|fetch|glab-resolved)|branch\..+\.(remote|merge)|user\.(name|email)"
    r"|commit\.gpgsign|merge\..+\.name|submodule\..+\.(url|active))$",
    re.IGNORECASE,
)
NO_BUILTIN_FSMONITOR: Final = ("core.usebuiltinfsmonitor", "false")
# git writes it into every submodule's git directory, and it moves the working tree anywhere else
SUBMODULE_WORKTREE_KEY = re.compile(r"^core\.worktree$", re.IGNORECASE)
# `git sparse-checkout` writes these into the worktree's own config.worktree; they shape only that worktree's checkout
SPARSE_CHECKOUT_KEYS: Final = ("core.sparsecheckout", "core.sparsecheckoutcone", "index.sparse")
SIBLING_CHECKOUT_KEY = re.compile(rf"^({'|'.join(map(re.escape, SPARSE_CHECKOUT_KEYS))})$", re.IGNORECASE)
# A CI checkout writes these: no automatic gc and no sparse checkout, so they run and hide nothing.
SWITCHED_OFF: Final = frozenset({("gc.auto", "0"), *((key, "false") for key in SPARSE_CHECKOUT_KEYS)})
HELPER_KEY = re.compile(r"^credential\.(.+\.)?helper$", re.IGNORECASE)
DEFAULT_HELPER_KEY = "credential.helper"
FORCED_KEYS = frozenset(key.lower() for key, _value in FORCED)
GITLINK_MODE = "160000 "
MAX_SUBMODULES = 64
#: Far above any local read; only a configuration that is a pipe nobody writes to takes longer.
LOCATE_SECONDS = 30.0


class GuardRefusalError(RuntimeError):
    pass


def _listing(real: str, options: Sequence[str], env: Mapping[str, str]) -> list[tuple[str, str, str]]:
    listed = read_git(real, options, "config", "--show-scope", "--list", "--includes", "-z", env=env)
    tokens = listed.decode().split("\0")
    entries = []
    for scope, record in zip(tokens[0::2], tokens[1::2], strict=False):
        name, _newline, value = record.partition("\n")
        entries.append((scope, name, value))
    return entries


def file_entries(real: str, path: Path, env: Mapping[str, str]) -> list[tuple[str, str]]:
    done = run_git(real, ["-C", "/"], "config", "--file", str(path), "--no-includes", "--list", "-z", env=env)
    if done.returncode != 0:
        msg = f"the guard cannot read {path}, which git may read for this repository"
        raise GuardRefusalError(msg)
    entries = []
    for record in os.fsdecode(done.stdout).split("\0"):
        if record:
            name, _newline, value = record.partition("\n")
            entries.append((name, value))
    return entries


def trusted_git() -> str | None:
    import shutil

    return shutil.which("git", path=TRUSTED_PATH)


def as_options(settings: Iterable[str]) -> list[str]:
    return [argument for setting in dict.fromkeys(settings) for argument in ("-c", setting)]


def _forced_options() -> list[str]:
    return as_options(f"{key}={value}" for key, value in FORCED)


def git_directories(real: str, options: Sequence[str], env: Mapping[str, str]) -> tuple[Path, Path] | None:
    """The repository's own git directory and its common one, read with every forced setting; ``None`` outside one."""
    forced = [*options, *_forced_options()]
    located = ("rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir")
    try:
        found = run_git(real, forced, *located, env=env, timeout=LOCATE_SECONDS)
    except TimeoutError as exc:
        msg = f"git did not say within {LOCATE_SECONDS:.0f} seconds which repository this is"
        raise GuardRefusalError(msg) from exc
    if found.returncode != 0:
        return None
    git_dir, common = map(Path, os.fsdecode(found.stdout).splitlines())
    return git_dir, common


def _config_files(
    real: str, options: Sequence[str], env: Mapping[str, str], judged: Path | None
) -> list[tuple[Path, bool]]:
    """Every configuration file of the repository, each with whether it belongs to another worktree than this one.

    *judged* stands in for the repository's shared file where git is given that copy of it. This worktree's own file
    is read beside it: git leaves that one out while the repository has it switched off, and it is not news later.
    """
    if (directories := git_directories(real, options, env)) is None:
        return []
    git_dir, common = directories
    own = (common / "config", git_dir / "config.worktree")
    others = [common / "config.worktree", *sorted(common.glob("worktrees/*/config.worktree"))]
    read = [(path, False) for path in (own if judged is None else (judged, own[1]))]
    read += [(path, True) for path in others if path not in own]
    present = [(path, other) for path, other in read if path.exists()]
    if irregular := [str(path) for path, _other in present if not path.is_file()]:
        msg = f"{', '.join(irregular)} is not a regular file, so the guard will not start a git that reads it"
        raise GuardRefusalError(msg)
    return present


def _populated_submodules(real: str, options: Sequence[str], env: Mapping[str, str]) -> list[Path]:
    forced = _forced_options()  # reading an index runs the repository's fsmonitor
    top = os.fsdecode(read_git(real, [*options, *forced], "rev-parse", "--show-toplevel", env=env)).rstrip("\n")
    if not top:
        return []
    staged = os.fsdecode(
        read_git(real, [*options, *forced], "ls-files", "--stage", "-z", "--full-name", ":/", env=env)
    ).split("\0")
    paths = (Path(top, record.partition("\t")[2]) for record in staged if record.startswith(GITLINK_MODE))
    return [path for path in paths if os.path.lexists(path / ".git")]


def _without_local_repository_variables(real: str, env: Mapping[str, str]) -> dict[str, str]:
    # git drops these when it enters a submodule, so reading a submodule's configuration must too
    local = set(os.fsdecode(read_git(real, ["-C", "/"], "rev-parse", "--local-env-vars", env=env)).split())
    return {name: value for name, value in env.items() if name not in local}


def repository_entries(
    real: str, options: Sequence[str], env: Mapping[str, str], judged: Path | None = None
) -> list[tuple[str, str]]:
    """The entries git may apply here: another worktree's sparse-checkout keys shape only its own checkout."""
    return [
        (name, value)
        for path, other_worktree in _config_files(real, options, env, judged)
        for name, value in file_entries(real, path, env)
        if not (other_worktree and SIBLING_CHECKOUT_KEY.match(name))
    ]


def submodule_entries(real: str, options: Sequence[str], env: Mapping[str, str]) -> list[tuple[str, str]]:
    pending = _populated_submodules(real, options, env)
    if not pending:
        return []
    inside = _without_local_repository_variables(real, env)
    entries: list[tuple[str, str]] = []
    entered = 0
    while pending:
        path = pending.pop()
        entered += 1
        if entered > MAX_SUBMODULES:
            msg = f"the repository holds more than {MAX_SUBMODULES} submodules, which the guard will not read"
            raise GuardRefusalError(msg)
        entries += repository_entries(real, ["-C", str(path)], inside)
        pending += _populated_submodules(real, ["-C", str(path)], inside)
    return entries


def is_listed(name: str) -> bool:
    return bool(
        INERT.match(name)
        or name.lower() in FORCED_KEYS
        or HELPER_KEY.match(name)
        or any(pattern.match(name) for pattern, _neutral in NAMED_BY_THE_REPOSITORY)
    )


def _is_switched_off(name: str, value: str) -> bool:
    return (name.lower(), value.lower()) in SWITCHED_OFF


def refusal(repository: Iterable[tuple[str, str]], submodules: Iterable[tuple[str, str]] = ()) -> str | None:
    unlisted = {name for name, value in repository if not is_listed(name) and not _is_switched_off(name, value)}
    unlisted |= {
        name
        for name, value in submodules
        if not is_listed(name) and not _is_switched_off(name, value) and not SUBMODULE_WORKTREE_KEY.match(name)
    }
    return f"the repository sets {', '.join(sorted(unlisted))}, which the guard does not list" if unlisted else None


def _contained_settings(names: Iterable[str]) -> list[str]:
    settings = [f"{key}={value}" for key, value in FORCED]
    for name in names:
        settings.extend(f"{name}={neutral}" for pattern, neutral in NAMED_BY_THE_REPOSITORY if pattern.match(name))
    return settings


class Contained:
    """What every git command the factory runs for a run's own directory is given, whoever starts it."""

    ENVIRONMENT: Final = {"GIT_ATTR_SOURCE": EMPTY_TREE, "GIT_PAGER": NO_PAGER, "GIT_NO_REPLACE_OBJECTS": "1"}
    # these print attributes and start no driver, so they read the checkout's own .gitattributes, not the empty tree
    READS_THE_CHECKOUTS_ATTRIBUTES: Final = frozenset({"check-attr"})

    @classmethod
    def environment(cls, subcommand: str | None) -> dict[str, str]:
        if subcommand in cls.READS_THE_CHECKOUTS_ATTRIBUTES:
            return {name: value for name, value in cls.ENVIRONMENT.items() if name != "GIT_ATTR_SOURCE"}
        return dict(cls.ENVIRONMENT)

    @staticmethod
    def base_environment(global_config: Path) -> dict[str, str]:
        return {"GIT_CONFIG_GLOBAL": str(global_config), "GIT_CONFIG_NOSYSTEM": "1", "PATH": TRUSTED_PATH}

    @staticmethod
    def options(names: Iterable[str]) -> list[str]:
        """``-c`` pairs: the forced settings, the pinned monitor and an inert value for what a repository names."""
        return as_options([*_contained_settings(names), "=".join(NO_BUILTIN_FSMONITOR)])


def trusted_entries(real: str, env: Mapping[str, str]) -> list[tuple[str, str]]:
    """The system and global entries: the account's own files, which no checkout writes."""
    return [(name, value) for scope, name, value in _listing(real, ["-C", "/"], env) if scope in {"system", "global"}]


def overrides(
    real: str, local: Sequence[tuple[str, str]], env: Mapping[str, str], kept: Sequence[tuple[str, str]] = ()
) -> list[str]:
    """The settings, placed after the caller's own: every helper reset, then the trusted ones and *kept* in order."""
    settings = _contained_settings(name for name, _value in local)
    trusted = [(name, value) for name, value in trusted_entries(real, env) if HELPER_KEY.match(name)]
    helper_keys = {DEFAULT_HELPER_KEY, *(name for name, _value in trusted), *(name for name, _value in kept)}
    for name, _value in local:
        if HELPER_KEY.match(name):
            helper_keys.add(name)
    settings.extend(f"{key}=" for key in sorted(helper_keys, key=str.lower))
    settings.extend(f"{name}={value}" for name, value in trusted)
    # never deduplicated: the caller's own reset must still clear what the trusted entries named before it
    return [*as_options(settings), *(word for name, value in kept for word in ("-c", f"{name}={value}"))]
