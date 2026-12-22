"""What a remote already holds, as commit shas this clone has — read from the remote, never from a tracking ref.

The commits a push newly exposes are the ones the REMOTE does not hold. A remote-tracking ref is a file the
pusher can write (``update-ref``, ``packed-refs``, ``git fetch . HEAD:refs/remotes/…``, a ``set-url`` plus
``fetch`` from another repository), so a range bounded by one can be emptied. This module is the one place
that answers the question, for the pre-push hook (through ``python -m``) and for ``t3 fast-push``.

The answer is the tip of every head ``git ls-remote --heads`` lists at the URL the push goes to, plus the sha
git reported for the ref being updated. A head whose commit this clone lacks (the remote moved since the last
fetch) is fetched from that same URL by its sha, writing no ref, so the walk is bounded by the remote's real
history. One sha the remote no longer serves (its head moved or was deleted after the listing) fails that whole fetch,
so the heads are listed once more, and when the listing changed, what it names now is what the remote holds; a head
that is still listed and cannot be fetched leaves the remote unlisted. Where runs write the checkouts the listing and
the fetch run in the repository's copy (:class:`~teatree.utils.git_forge.ForgeGit`), and the fetched commits reach
the clone from the copy by id. A listing is trusted only when it
comes from the place the push goes (:meth:`~teatree.utils.git_forge.ForgeGit.listing_refusal`): a URL that git
would rewrite for listing, or whose push URL is not the one given, is treated as unlistable. An unlistable
remote holds only what git reported, so the range to scan gets wider and never narrower.

Stdlib only: the hook runs it with ``python -S`` and ``PYTHONPATH`` at the checkout's own ``src``.
"""

import os
import re
import shutil
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from teatree.deploy_roles import in_control_plane
from teatree.utils.git_forge import PUSH_REMOTE, ForgeGit
from teatree.utils.run import TimeoutExpired, run_allowed_to_fail

__all__ = ["RemoteHoldings", "remote_holdings"]

_SHA = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_LISTING_TIMEOUT_S = 120
_FETCH_TIMEOUT_S = 600
_LOCAL_TIMEOUT_S = 30
_LOW_SPEED = ("-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=60")


@dataclass(frozen=True, slots=True)
class RemoteHoldings:
    """The commits the remote is known to hold, and whether its heads could be listed to find them."""

    tips: tuple[str, ...]
    listed: bool
    reason: str = ""

    @property
    def refusal(self) -> str:
        if self.listed:
            return ""
        return f"{self.reason}, so the commits this push adds cannot be told; nothing was pushed"


def _git(
    repo: Path,
    *args: str,
    timeout: int = _LOCAL_TIMEOUT_S,
    stdin: str = "",
    env_override: Mapping[str, str] | None = None,
) -> str | None:
    """Stdout of ``git *args`` in *repo*, or ``None`` when git failed, timed out or is missing."""
    git = shutil.which("git")
    if git is None:
        return None
    env = {**os.environ, **(env_override or {}), "GIT_TERMINAL_PROMPT": "0"}
    try:
        result = run_allowed_to_fail(
            [git, *args], expected_codes=None, cwd=repo, env=env, stdin_text=stdin, timeout=timeout
        )
    except (OSError, TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def _commits_held_here(repo: Path, shas: list[str]) -> list[str]:
    if not shas:
        return []
    checked = _git(repo, "cat-file", "--batch-check=%(objectname) %(objecttype)", stdin="\n".join(shas) + "\n")
    held = [line.split()[0] for line in (checked or "").splitlines() if line.endswith(" commit")]
    return list(dict.fromkeys(held))


@dataclass(frozen=True, slots=True)
class _Remote:
    """Where a push goes: its address, the remote's name in the clone, and what the environment adds to reach it."""

    url: str
    name: str
    env: Mapping[str, str] | None
    forge: ForgeGit

    def git(self, repo: Path, *args: str, timeout: int) -> str | None:
        """Stdout of a git that reaches the remote: in *repo*, or where runs write the checkouts in its copy."""
        if not in_control_plane():
            named = (self.url if word == PUSH_REMOTE else word for word in args)
            return _git(repo, *named, timeout=timeout, env_override=self.env)
        env = {**os.environ, **(self.env or {}), "GIT_TERMINAL_PROMPT": "0"}
        try:
            done = self.forge.run(args, env=env, timeout=timeout)
        except (OSError, TimeoutExpired):
            return None
        return done.stdout if done.returncode == 0 else None

    def heads(self, repo: Path) -> list[str] | None:
        listing = self.git(repo, *_LOW_SPEED, "ls-remote", "--heads", PUSH_REMOTE, timeout=_LISTING_TIMEOUT_S)
        if listing is None:
            return None
        return [line.split("\t", 1)[0] for line in listing.splitlines() if _SHA.match(line.split("\t", 1)[0])]

    def fetch_by_sha(self, repo: Path, shas: list[str]) -> None:
        fetched = self.git(
            repo,
            *_LOW_SPEED,
            "-c",
            "maintenance.auto=false",
            "fetch",
            "--quiet",
            "--no-tags",
            "--no-write-fetch-head",
            "--no-recurse-submodules",
            PUSH_REMOTE,
            *shas,
            timeout=_FETCH_TIMEOUT_S,
        )
        if fetched is not None:
            self.forge.bring_back(*shas, timeout=_FETCH_TIMEOUT_S)


def _fetched(repo: Path, remote: _Remote, heads: list[str], reported: list[str]) -> tuple[list[str], list[str]]:
    """The commits held here once the heads this clone lacks were fetched, and the heads still absent."""
    held = _commits_held_here(repo, [*heads, *reported])
    if absent := [head for head in dict.fromkeys(heads) if head not in held]:
        remote.fetch_by_sha(repo, absent)
        held = _commits_held_here(repo, [*heads, *reported])
    return held, [head for head in absent if head not in held]


def _held_after_fetching_the_missing_heads(
    repo: Path, remote: _Remote, heads: list[str], reported: list[str]
) -> RemoteHoldings:
    held, unfetched = _fetched(repo, remote, heads, reported)
    if unfetched and (now := remote.heads(repo)) is not None and set(now) != set(heads):
        heads = now
        held, unfetched = _fetched(repo, remote, heads, reported)
    if unfetched:
        reason = (
            f"could not fetch {len(unfetched)} of the {len(set(heads))} heads the remote lists that this clone lacks"
        )
        return RemoteHoldings(tuple(held), listed=False, reason=reason)
    return RemoteHoldings(tuple(held), listed=True)


def remote_holdings(  # noqa: PLR0913  # gate-relax[complexity_suppression]: one listing: where it is read, as whom, and what git already reported.
    repo: Path,
    *,
    remote_url: str,
    remote_name: str,
    reported_shas: Sequence[str] = (),
    env_override: Mapping[str, str] | None = None,
    forge: ForgeGit | None = None,
) -> RemoteHoldings:
    """The commits the remote at *remote_url* holds that *repo* has, with *reported_shas* (git's own word) added.

    *forge* is the push's own, bound to the address it was judged on; without one the checkout's remote is read.
    """
    reported = [sha for sha in reported_shas if _SHA.match(sha)]
    env = {**os.environ, **(env_override or {}), "GIT_TERMINAL_PROMPT": "0"}
    through = forge if forge is not None else ForgeGit(str(repo), remote_name)
    if reason := through.listing_refusal(remote_url, env=env):
        return RemoteHoldings(tuple(_commits_held_here(repo, reported)), listed=False, reason=reason)
    remote = _Remote(remote_url, remote_name, env_override, through)
    if (heads := remote.heads(repo)) is None:
        reason = "could not list the heads of the remote (git ls-remote failed)"
        return RemoteHoldings(tuple(_commits_held_here(repo, reported)), listed=False, reason=reason)
    return _held_after_fetching_the_missing_heads(repo, remote, heads, reported)


def main(argv: list[str] | None = None) -> int:
    """``python -m teatree.hooks.remote_holds <remote-url> <remote-name> [<reported-sha> ...]``: one tip per line."""
    args = sys.argv[1:] if argv is None else argv
    try:
        remote_url, remote_name, *reported = args
    except ValueError:
        sys.stderr.write("usage: remote_holds <remote-url> <remote-name> [<reported-sha> ...]\n")
        return 2
    holdings = remote_holdings(Path.cwd(), remote_url=remote_url, remote_name=remote_name, reported_shas=reported)
    if not holdings.listed:
        sys.stderr.write(
            f"⚠ push privacy gate: {holdings.reason} — scanning every commit reachable from the pushed sha that "
            "the reported remote sha does not hold (wider, never narrower).\n"
        )
    sys.stdout.write("".join(f"{tip}\n" for tip in holdings.tips))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
