"""The forge's hook repositories a project's default branch pins: the worker mirrors them, a slot's prek reads them."""

import logging
import os
import re
import string
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

import httpx

from teatree.agent_sandbox.bot_forge_read import default_branch_file
from teatree.agent_sandbox.env_scope import HOOK_REDIRECTS_FILE, hook_mirror_root
from teatree.core.intake.repo_scope import host_aware_owns, identity_from_host_and_slug
from teatree.core.overlay_loader import OverlayConfigResolver
from teatree.core.worktree.clone_provision import CloneFailure, failure_of
from teatree.forge_identity.forge_auth import GITLAB_HOST
from teatree.forge_identity.introspect import UNREADABLE_ERRORS
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.git_run import git_env_non_interactive, run_with_status
from teatree.utils.prek_config import PREK_CONFIG_NAMES, UNPARSABLE, parsed_config
from teatree.utils.run import TimeoutExpired
from teatree.utils.secrets import SecretStoreError

logger = logging.getLogger(__name__)

FETCH_SECONDS: Final = 120.0
PROJECT_PATH = re.compile(r"\w[\w.-]*(/\w[\w.-]*)+")
REV = re.compile(r"\w[\w./-]*")
_PATH_CHARS = string.ascii_letters + string.digits + "_.-/"


@dataclass(frozen=True, slots=True)
class Unmirrored:
    project: str
    rev: str
    cause: str
    failure: CloneFailure

    @property
    def lasting(self) -> bool:
        """No retry turns it into a success: the forge has no such repository, or refused the bot's credential."""
        return self.failure in {CloneFailure.NOT_FOUND, CloneFailure.AUTH}


def forge_project(url: object) -> str:
    parts = urlsplit(url) if isinstance(url, str) else None
    if parts is None or parts.scheme != "https" or parts.netloc != GITLAB_HOST:
        return ""
    path = parts.path.strip("/").removesuffix(".git")
    owned = host_aware_owns(
        OverlayConfigResolver.owned_repos(FACTORY_OVERLAY), identity_from_host_and_slug(GITLAB_HOST, path)
    )
    return path if owned and PROJECT_PATH.fullmatch(path) and ".." not in path else ""


def _owned_or_warned(project: str, url: object) -> str:
    if (hook_project := forge_project(url)) or not isinstance(url, str) or urlsplit(url).netloc != GITLAB_HOST:
        return hook_project
    logger.warning("%s pins %s, which is not an owned repository: the worker does not mirror it", project, url)
    return ""


def _default_branch_config(project: str) -> tuple[str, str]:
    """The name and text of the first hook config prek reads that the default branch holds; empty when none is read."""
    answer = ""
    for name in PREK_CONFIG_NAMES:
        try:
            return name, default_branch_file(project, name)
        except (*UNREADABLE_ERRORS, SecretStoreError) as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            answer = type(exc).__name__ if status is None else f"HTTP {status}"
            if status != httpx.codes.NOT_FOUND:
                break
    logger.warning(
        "none of %s of %s was read from the forge (%s): no hook repository is mirrored",
        ", ".join(PREK_CONFIG_NAMES),
        project,
        answer,
    )
    return "", ""


def _pinned(project: str) -> dict[str, str]:
    try:
        config = parsed_config(*_default_branch_config(project))
    except UNPARSABLE:
        return {}
    entries = config.get("repos")
    return {
        hook_project: entry["rev"]
        for entry in (entries if isinstance(entries, list) else [])
        if isinstance(entry, dict)
        and (hook_project := _owned_or_warned(project, entry.get("repo")))
        and isinstance(entry.get("rev"), str)
        and REV.fullmatch(entry["rev"])
    }


def _mirrored(root: Path, project: str, rev: str) -> str:
    """The fetch failure that kept *rev* of *project* out of its mirror, or empty once the mirror holds it."""
    mirror, env = root / f"{project}.git", git_env_non_interactive()
    present = (mirror / "HEAD").is_file()
    holds = ["cat-file", "-e", f"{rev}^{{commit}}"]
    if present and run_with_status(repo=str(mirror), args=holds, env=env, timeout=FETCH_SECONDS).returncode == 0:
        return ""
    mirror.parent.mkdir(parents=True, exist_ok=True)
    if not (root / project).is_symlink():
        (root / project).symlink_to(mirror.name)
    init = ["init", "--bare", "--quiet", mirror.name]
    if (
        not present
        and (made := run_with_status(repo=str(mirror.parent), args=init, env=env, timeout=FETCH_SECONDS)).returncode
    ):
        return made.stderr.strip() or "git init failed"
    url = f"https://{GITLAB_HOST}/{project}.git"
    fetch = ["fetch", "--quiet", "--prune", url, "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*"]
    fetched = run_with_status(repo=str(mirror), args=fetch, env=env, timeout=FETCH_SECONDS)
    return (fetched.stderr.strip() or f"git fetch ended with status {fetched.returncode}") if fetched.returncode else ""


def _mirrors_under(root: Path) -> list[str]:
    found: list[str] = []
    for directory, subdirectories, _files in os.walk(root):
        for name in [name for name in subdirectories if name.endswith(".git")]:
            subdirectories.remove(name)
            if (Path(directory) / name / "HEAD").is_file():
                found.append(str((Path(directory) / name).relative_to(root)).removesuffix(".git"))
    return sorted(found)


def _redirects(root: Path, projects: list[str]) -> str:
    """Git rewrites the longest matching URL prefix, so each mirror also maps every longer path back to itself."""
    mirrored = set(projects)
    lines: list[str] = []
    for project in projects:
        forge = f"https://{GITLAB_HOST}/{project}"
        lines += [f'[url "file://{root / project}"]\n\tinsteadOf = {forge}\n']
        lines += [f'[url "file://{root / project}.git"]\n\tinsteadOf = {forge}.git\n']
        lines += [
            f'[url "{forge}{char}"]\n\tinsteadOf = {forge}{char}\n'
            for char in _PATH_CHARS
            if f"{project}{char}" not in mirrored
        ]
    return "".join(lines)


def _write_redirects(root: Path) -> None:
    """A slot's git sends each mirrored project, and only those, to its mirror; every other forge URL goes direct."""
    redirects = _redirects(root, _mirrors_under(root))
    descriptor, staged = tempfile.mkstemp(dir=root, prefix=f".{HOOK_REDIRECTS_FILE}.")
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(redirects)
    Path(staged).chmod(0o644)
    Path(staged).replace(root / HOOK_REDIRECTS_FILE)


def mirror_hook_repos(project: str) -> list[Unmirrored]:
    root = hook_mirror_root()
    unmirrored: list[Unmirrored] = []
    for hook_project, rev in _pinned(project).items():
        try:
            failure = _mirrored(root, hook_project, rev)
        except (OSError, TimeoutExpired) as exc:
            failure = type(exc).__name__
        if failure:
            unmirrored.append(Unmirrored(hook_project, rev, failure.splitlines()[-1], failure_of(failure)))
    if root.is_dir():
        try:
            _write_redirects(root)
        except OSError as exc:
            logger.warning("the slot redirects under %s were not rewritten (%s)", root, type(exc).__name__)
    return unmirrored
