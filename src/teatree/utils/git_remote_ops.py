"""Invoking remote/config operations that shell out to git.

The remote partition of :mod:`teatree.utils.git` that actually spawns a
process — ``git remote get-url`` / ``git config`` — distinct from the pure,
no-I/O URL parsing in :mod:`teatree.utils.git_remote`. Runs through the
:mod:`teatree.utils.git_run` runners.
"""

from dataclasses import dataclass
from subprocess import TimeoutExpired

from teatree.utils.git_remote import slug_from_remote, web_base_from_remote
from teatree.utils.git_run import git_env_non_interactive, git_env_without_overrides, run, run_with_status
from teatree.utils.run import CommandFailedError


def remote_url(repo: str = ".", remote: str = "origin", *, checkout_root: bool = False) -> str:
    args = ["remote", "get-url", remote]
    if checkout_root:
        result = run_with_status(repo=repo, args=["--git-dir=.git", *args], env=git_env_without_overrides())
        return result.stdout.strip() if result.returncode == 0 else ""
    return run(repo=repo, args=args)


def origin_web_url(repo: str) -> str:
    """The web address of *repo*'s origin, ``https://host/namespace/name``, or empty when it names none."""
    try:
        address = remote_url(repo=repo)
    except (CommandFailedError, OSError):
        return ""
    base, slug = web_base_from_remote(address), slug_from_remote(address)
    return f"{base}/{slug}" if base and slug else ""


def remote_slug(repo: str = ".", remote: str = "origin", *, checkout_root: bool = False) -> str:
    if not checkout_root and "/" in repo and not repo.startswith("/") and ":" not in repo and "@" not in repo:
        return repo
    url = remote_url(repo=repo, remote=remote, checkout_root=checkout_root)
    if not url:
        return ""
    cleaned = url.rstrip("/")
    cleaned = cleaned.removesuffix(".git")
    if "@" in cleaned and ":" in cleaned and "://" not in cleaned:
        return cleaned.split(":", 1)[1]
    if "://" in cleaned:
        host_and_path = cleaned.split("://", 1)[1].split("/", 1)
        if len(host_and_path) > 1:
            return host_and_path[1]
    return ""


def config_value(repo: str = ".", key: str = "") -> str:
    return run(repo=repo, args=["config", key])


def configured_remote_url(repo: str, remote: str = "origin") -> str:
    """The configured remote address before Git applies URL rewrites."""
    try:
        return config_value(repo=repo, key=f"remote.{remote}.url")
    except (CommandFailedError, OSError):
        return ""


REMOTE_REF_TIMEOUT_SECONDS = 30


@dataclass(frozen=True, slots=True)
class RemoteRefListing:
    heads: frozenset[str] | None
    timed_out: bool = False


def list_remote_refs(repo: str) -> RemoteRefListing:
    try:
        result = run_with_status(
            repo=repo,
            args=["ls-remote", "--heads", "origin"],
            env=git_env_non_interactive(),
            timeout=REMOTE_REF_TIMEOUT_SECONDS,
        )
    except TimeoutExpired:
        return RemoteRefListing(None, timed_out=True)
    except OSError:
        return RemoteRefListing(None)
    if result.returncode != 0:
        return RemoteRefListing(None)
    names = frozenset(
        line.partition("refs/heads/")[2] for line in result.stdout.splitlines() if "\trefs/heads/" in line
    )
    return RemoteRefListing(names)
