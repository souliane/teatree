"""What the remotes hold right now, asked of the remote itself and never read off a local tracking ref."""

import re
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlparse

from teatree.cleanup_proof.listing_cache import ListingCache
from teatree.utils import git
from teatree.utils.env import carrying_scope
from teatree.utils.git_network_budget import SPENT_MARKER
from teatree.utils.git_read_login import read_login_env
from teatree.utils.git_run import git_env_non_interactive, run_with_status
from teatree.utils.run import CommandFailedError, TimeoutExpired, git_network_refusals, redact_secrets, run_checked

LS_REMOTE_TIMEOUT_SECONDS = 30.0
REUSABLE_FOR_SECONDS = 120.0


@dataclass(frozen=True, slots=True)
class LiveRemote:
    """The commits every answering remote points a branch or tag at; ``failure`` says why none could be read."""

    tips: frozenset[str] = frozenset()
    heads: dict[str, str] = field(default_factory=dict)
    failure: str = ""


def read_live_remote(repo: str, *, max_age: float = 0.0) -> LiveRemote:
    return _ask_every_remote(repo, max_age=max_age)


def commits_on_no_live_ref(repo: str, base: str, live: LiveRemote) -> list[str]:
    """``<sha> <subject>`` lines of ``base``'s commits that no ref the remotes returned reaches."""
    present = _commits_present(repo, live.tips)
    unshipped = _unreachable_from(repo, base, present)
    if unshipped and len(present) < len(live.tips):
        refused_before = git_network_refusals()
        refreshed = git.fetch_all_prune(repo)
        present = _commits_present(repo, live.tips)
        unshipped = _unreachable_from(repo, base, present)
        if unshipped and not refreshed and len(present) < len(live.tips):
            message = "some tips the remote lists could not be fetched, so what it holds is not fully known"
            if git_network_refusals() > refused_before:
                message = f"{message} ({SPENT_MARKER} this tick is spent)"
            raise CommandFailedError(["git", "fetch", "--all", "--prune"], 1, "", message)
    return unshipped


def _ask_every_remote(repo: str, *, max_age: float) -> LiveRemote:
    remotes = git.run(repo=repo, args=["remote"]).split()
    if not remotes:
        return LiveRemote(failure="the clone has no remote to ask")
    trusted, identity_failure = _trusted_remotes(repo, remotes)
    if identity_failure:
        return LiveRemote(failure=identity_failure)
    if not trusted:
        return LiveRemote(failure="the clone has no external remote to ask")
    # A login is looked up in the database, whose connection belongs to this thread and not to the pool's.
    logins = {
        remote: read_login_env(url) if ListingCache.for_url(url).read(max_age) is None else {}
        for remote, url in trusted.items()
    }
    with ThreadPoolExecutor(max_workers=len(trusted)) as pool:
        listed = carrying_scope(lambda remote: _listing(repo, remote, trusted[remote], max_age, logins[remote]))
        answers = list(pool.map(listed, trusted))
    tips: set[str] = set()
    heads: dict[str, str] = {}
    for remote, (lines, _failure) in zip(trusted, answers, strict=True):
        for line in lines:
            sha, _, ref = line.partition("\t")
            tips.add(sha)
            if ref.startswith("refs/heads/"):
                heads[f"{remote}/{ref.removeprefix('refs/heads/')}"] = sha
    if any(SPENT_MARKER in failure for _lines, failure in answers):
        why = "; ".join(failure for _lines, failure in answers if failure)
        return LiveRemote(failure=f"the remotes were not all asked ({', '.join(trusted)}): {why}")
    if all(failure for _lines, failure in answers):
        why = "; ".join(failure for _lines, failure in answers)
        return LiveRemote(failure=f"no remote answered ({', '.join(trusted)}): {why}")
    return LiveRemote(tips=frozenset(tips), heads=heads)


def _trusted_remotes(repo: str, remotes: list[str]) -> tuple[dict[str, str], str]:
    try:
        own_common = _common_git_dir(Path(repo))
    except (CommandFailedError, OSError, ValueError) as exc:
        return {}, f"the clone identity could not be resolved ({exc})"
    trusted: dict[str, str] = {}
    unresolved: list[str] = []
    for remote in remotes:
        try:
            url = git.run_strict(repo=repo, args=["remote", "get-url", remote])
            local = _local_remote_path(Path(repo), url)
            if local is None or _common_git_dir(local) != own_common:
                trusted[remote] = url if local is None else str(local)
        except (CommandFailedError, OSError, ValueError) as exc:
            unresolved.append(f"{remote}: {exc}")
    if trusted:
        return trusted, ""
    if unresolved:
        remote_names = ", ".join(remotes)
        failures = "; ".join(unresolved)
        return (
            {},
            f"no remote answered ({remote_names}); remote identity could not be resolved ({failures})",
        )
    return {}, ""


def _local_remote_path(repo: Path, url: str) -> Path | None:
    parsed = urlparse(url)
    if parsed.scheme == "file":
        if parsed.netloc not in {"", "localhost"}:
            message = f"file remote host {parsed.netloc} is not local"
            raise ValueError(message)
        candidate = Path(unquote(parsed.path))
    elif parsed.scheme or _is_scp_style(url):
        return None
    else:
        candidate = Path(url).expanduser()
        if not candidate.is_absolute():
            candidate = repo / candidate
    return candidate.resolve(strict=True)


def _is_scp_style(url: str) -> bool:
    prefix, separator, _path = url.partition(":")
    return bool(separator and "/" not in prefix and "\\" not in prefix)


def _common_git_dir(repo: Path) -> Path:
    common = git.run_strict(repo=str(repo), args=["rev-parse", "--path-format=absolute", "--git-common-dir"])
    if not common:
        message = f"{repo} has no common git directory"
        raise ValueError(message)
    return Path(common).resolve(strict=True)


def _ls_remote(repo: str, remote: str, login: Mapping[str, str]) -> tuple[list[str], str]:
    """What ``remote`` lists, or why it did not answer: git's own message, never a silent empty list."""
    try:
        result = run_with_status(
            repo=repo,
            args=["ls-remote", "--heads", "--tags", remote],
            env={**git_env_non_interactive(), **login},
            timeout=LS_REMOTE_TIMEOUT_SECONDS,
        )
    except TimeoutExpired:
        return [], f"{remote}: ls-remote timed out after {LS_REMOTE_TIMEOUT_SECONDS:.0f}s"
    if result.returncode == 0:
        return result.stdout.splitlines(), ""
    message = " ".join((result.stderr or "").split()) or f"ls-remote exited {result.returncode}"
    return [], f"{remote}: {redact_secrets(message)}"


def _listing(
    repo: str, remote: str, destination: str, max_age: float, login: Mapping[str, str]
) -> tuple[list[str], str]:
    cache = ListingCache.for_url(destination)
    with cache.locked() if max_age > 0 else nullcontext():
        if (cached := cache.read(max_age)) is not None:
            lines, failure = cached
        else:
            lines, failure = _ls_remote(repo, remote, login)
            failure = failure.removeprefix(f"{remote}: ")
            if SPENT_MARKER not in failure:
                cache.write(lines, _without_addresses(failure, destination))
    return lines, f"{remote}: {failure}" if failure else ""


def _without_addresses(failure: str, destination: str) -> str:
    return re.sub(r"\b[\w+.-]+://[^\s'\"]+", "<remote>", failure).replace(destination, "<remote>")


def ls_remote(repo: str, remote: str) -> list[str] | None:
    """The refs ``remote`` lists, or None when it did not answer."""
    lines, unanswered = _ls_remote(repo, remote, read_login_env(git.run(repo=repo, args=["remote", "get-url", remote])))
    return None if unanswered else lines


def _commits_present(repo: str, shas: frozenset[str]) -> list[str]:
    if not shas:
        return []
    checked = run_checked(
        ["git", "-C", repo, "cat-file", "--batch-check"], stdin_text="".join(f"{sha}\n" for sha in sorted(shas))
    )
    return [
        sha for sha, kind, *_ in (line.split() for line in checked.stdout.splitlines()) if kind in {"commit", "tag"}
    ]


def _unreachable_from(repo: str, base: str, tips: list[str]) -> list[str]:
    listed = run_checked(
        ["git", "-C", repo, "log", "--oneline", base, "--stdin"], stdin_text="".join(f"^{sha}\n" for sha in tips)
    )
    return [line for line in listed.stdout.splitlines() if line.strip()]
