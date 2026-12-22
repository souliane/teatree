"""Credentialed git for a checkout, and the history reads beside it: in the checkout, or in its repository copy.

Where runs write the checkouts (``in_control_plane``), a fetch, ``ls-remote`` or push never runs in the checkout. It
runs in the account's own copy of the repository (:mod:`teatree.utils.git_containment.mirror`), against the remote's
address read from the checkout as data and judged (:class:`ForgeAddress`), so nothing the checkout's configuration
names takes part in it. The checkout's commits reach the copy by commit id (:meth:`ForgeGit.local`), and fetched refs
reach the checkout only through :meth:`ForgeGit.bring_back`, a fetch from the copy that carries no credential.
Uncontained, every call runs in the checkout as it always has.
"""

import functools
import logging
import re
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit
from uuid import uuid4

from teatree.config.repos_row import RemoteRepository
from teatree.deploy_roles import in_control_plane
from teatree.utils.command_redaction import shown_address
from teatree.utils.default_tip import RemoteTip, remote_tip
from teatree.utils.env import environ
from teatree.utils.forge import FORGE_HOSTS, PUSH_REMOTE_ENV_PREFIX
from teatree.utils.git_containment.argv import carried, verb_index
from teatree.utils.git_containment.control_plane import REFUSED_STATUS, ControlPlaneRefusalError, prepare
from teatree.utils.git_containment.mirror import COMMIT_ID, Mirror, MirrorRefusalError, MirrorRoot
from teatree.utils.git_run import replace_free_runner
from teatree.utils.run import CompletedProcess, run_allowed_to_fail, run_bounded_group

logger = logging.getLogger(__name__)

#: Stands for the remote in an argument list: its name in the checkout, its judged address in the copy.
REMOTE: Final = "\0remote\0"
#: Stands for where a push goes: the remote's push address, as ``git remote get-url --push`` answers it.
PUSH_REMOTE: Final = "\0push-remote\0"
FORGE_PATH: Final = re.compile(r"[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)+")
#: A fetch into the copy writes no ``FETCH_HEAD`` (not part of a copy's layout) and maps branches as a remote would.
FETCH_INTO_COPY: Final = ("--no-write-fetch-head",)
#: What a copy's layout cannot hold, or what has no meaning against one address.
REFUSED_IN_COPY: Final = frozenset({"--all", "--multiple", "--depth", "--deepen", "--shallow-since", "--unshallow"})
UPSTREAM_FLAGS: Final = frozenset({"-u", "--set-upstream"})
LEASE: Final = "--force-with-lease"
BRANCHES: Final = "refs/heads/"
#: The verbs :meth:`ForgeGit.reads` sends to the remote; every other one reads the checkout.
REMOTE_READS: Final = frozenset({"ls-remote", "fetch"})
#: An empty value clears every push option configured before it, whenever it was written.
NO_CONFIGURED_PUSH_OPTIONS: Final = ("-c", "push.pushOption=")
REMOTE_READ_SECONDS: Final = 120.0
#: An scp-style address, ``[user@]host:path``.
SCP_ADDRESS: Final = re.compile(r"(?:[^@/]+@)?([^:/]+):(.+)")


def repository_of(address: str) -> str:
    """The repository *address* names, spelled one way: host and path of a URL or scp-style address, else the path."""
    text = address.strip()
    try:
        parts = urlsplit(text) if "://" in text else None
    except ValueError:
        parts = None
    if parts is not None:
        path = parts.path.strip("/")
        place = path if parts.scheme == "file" else f"{(parts.hostname or '').lower()}/{path}"
    elif scp := SCP_ADDRESS.fullmatch(text):
        place = f"{scp[1].lower()}/{scp[2]}"
    else:
        place = text
    return place.strip("/").removesuffix(".git").rstrip("/")


@dataclass(frozen=True, slots=True)
class ForgeAddress:
    """A remote's address that names a repository on a forge the factory holds credentials for, over https only."""

    url: str
    name: str

    @classmethod
    def from_url(cls, url: str) -> "ForgeAddress":
        try:
            parts = urlsplit(url)
        except ValueError as exc:
            msg = f"{shown_address(url)!r} is not an address"
            raise MirrorRefusalError(msg) from exc
        path = parts.path.strip("/").removesuffix(".git")
        exact = parts.scheme == "https" and parts.netloc in FORGE_HOSTS.values() and not (parts.query or parts.fragment)
        if not (exact and FORGE_PATH.fullmatch(path) and not {".", ".."} & set(path.split("/"))):
            hosts = " or ".join(sorted(FORGE_HOSTS.values()))
            msg = f"{shown_address(url)!r} is not an https address of a repository on {hosts}"
            raise MirrorRefusalError(msg)
        return cls(url, f"{parts.netloc}/{path}")

    @property
    def project(self) -> str:
        """The repository path the address names; ``""`` for an address pinned without a name."""
        return self.name.partition("/")[2]


@dataclass(frozen=True, slots=True)
class _Copy:
    mirror: Mirror
    fetch: ForgeAddress
    push: ForgeAddress


@dataclass(frozen=True, slots=True)
class ForgeGit:
    """Credentialed and history git for one checkout: in the checkout uncontained, in its repository copy contained."""

    checkout: str
    remote: str = "origin"
    #: The address a push was judged on, read once; where runs write the checkouts every remote call then uses it.
    push_to: ForgeAddress | None = None

    def run(
        self, args: Sequence[str], *, env: dict[str, str] | None = None, timeout: float | None = None
    ) -> CompletedProcess[str]:
        """*args* (``REMOTE`` standing for the remote) where they belong; a refused copy or listing answers refusal."""
        push = _verb(args) == "push"
        try:
            url = self._send_destination(args, env=env) if push else ""
            if not in_control_plane():
                return self._run_here(args, env, timeout, push_url=url)
            if push and (refused := self._hooks_refusal(args, env)) is not None:
                return refused
            copy = self._copy()
            if push:
                self.match_push_url(url, copy.push.url)
            words = self._in_copy(list(args), copy)
            with copy.mirror.used() as path:
                cleared = NO_CONFIGURED_PUSH_OPTIONS if push else ()
                copy_git = ["git", "-C", str(copy.mirror.root.path), "--git-dir", str(path)]
                argv = carried(args, [*copy_git, *cleared, *words])
                done = self._start(argv, env, timeout)
        except MirrorRefusalError as exc:
            logger.warning("git %s for %s was refused: %s", _verb(args), self.checkout, exc)
            return CompletedProcess(list(args), REFUSED_STATUS, "", str(exc))
        if done.returncode == 0 and push and UPSTREAM_FLAGS & set(args):
            self._upstream_back(words)
        return done

    def _send_destination(self, args: Sequence[str], *, env: dict[str, str] | None) -> str:
        if (
            args[0] != "push"
            or args.count(REMOTE) != 1
            or any(not word.startswith("-") for word in args[1 : args.index(REMOTE)])
            or any(word.partition("=")[0] == "--repo" for word in args)
        ):
            msg = "the push must name its configured remote as its only destination"
            raise MirrorRefusalError(msg)
        return self.checked_push_url(env=env)

    @staticmethod
    def match_push_url(resolved: str, sent: str) -> None:
        if reason := RemoteRepository.push_refusal(sent):
            raise MirrorRefusalError(reason)
        if (target := RemoteRepository.from_url(resolved)) is not None and RemoteRepository.from_url(sent) != target:
            msg = "the push address and Git's resolved destination name different repositories"
            raise MirrorRefusalError(msg)

    def _run_here(
        self, args: Sequence[str], env: dict[str, str] | None, timeout: float | None, *, push_url: str
    ) -> CompletedProcess[str]:
        verb = _verb(args)
        names = {REMOTE: self.remote}
        config: list[str] = []
        words = list(args)
        if self.push_to is not None and verb == "push" and self._push_address(env) != self.push_to.url:
            return CompletedProcess(list(args), REFUSED_STATUS, "", "the push address changed")
        reads_the_push = self.push_to is not None and (PUSH_REMOTE in args or (verb in REMOTE_READS and REMOTE in args))
        if push_url or reads_the_push:
            pinned = self._pinned_remote(push_url or self.push_url(), env)
            if pinned is None:
                return CompletedProcess(list(args), REFUSED_STATUS, "", "git would rewrite the judged push URL")
            name, config, env = pinned
            names.update({REMOTE: name, PUSH_REMOTE: name})
            if LEASE in words:
                words.remove(LEASE)
                words.extend(self._lease(spec) for spec in words if ":" in spec and not spec.startswith("-"))
        elif PUSH_REMOTE in args:
            names[PUSH_REMOTE] = here = self._push_remote_here()
            if refusal := self.listing_refusal(self._listed_at(here, env), env=env):
                logger.warning("git %s for %s was refused: %s", verb, self.checkout, refusal)
                return CompletedProcess(list(args), REFUSED_STATUS, "", refusal)
        named = [names.get(word, word) for word in words]
        done = self._start(carried(args, ["git", "-C", self.checkout, *config, *named]), env, timeout)
        if done.returncode == 0 and _verb(args) == "push" and UPSTREAM_FLAGS & set(args):
            self._upstream_back(named)
        return done

    def _hooks_refusal(self, args: Sequence[str], env: dict[str, str] | None) -> CompletedProcess[str] | None:
        """The checkout's own verdict on its push hooks: the copy runs none, so the caller's word must say they ran."""
        try:
            prepare(carried(args, ["git", "-C", self.checkout, "push"]), env=env, cwd=None, timeout=None)
        except ControlPlaneRefusalError as exc:
            return CompletedProcess(list(args), exc.returncode, exc.stdout, exc.stderr)
        return None

    @property
    def destination(self) -> str:
        """What a push names as where it goes: the judged address once pinned, else the remote's name."""
        return self.push_to.url if self.push_to is not None else self.remote

    def split_addresses(self) -> str:
        """Why the remote's fetch and push addresses name different repositories; ``""`` when they name one."""
        if self.push_to is not None:
            return ""
        local = replace_free_runner(self.checkout)
        configured = self._config(f"remote.{self.remote}.url")
        pairs = (
            ("as configured", configured, self._config(f"remote.{self.remote}.pushurl") or configured),
            (
                "as git resolves them",
                local("remote", "get-url", self.remote)[1],
                local("remote", "get-url", "--push", self.remote)[1],
            ),
        )
        for how, fetched, pushed in pairs:
            if not fetched.strip():
                return f"the remote {self.remote} has no address ({how})"
            if repository_of(fetched) != repository_of(pushed):
                return f"the fetch and push addresses of {self.remote} ({how}) name different repositories"
        return ""

    def listing_refusal(self, url: str, *, env: dict[str, str] | None = None) -> str:
        """``""`` when a listing at *url* comes from where the remote's push goes, else why it would not.

        ``url.<base>.insteadOf`` aimed at another repository with an identity ``pushInsteadOf`` keeps the push on the
        real remote while a listing at the same URL reads the other one, so a URL git would rewrite is not listed.
        """
        if self.push_to is not None:
            if url != self.push_to.url:
                return "could not list the heads: the URL is not the push address judged"
        else:
            if not (pushed_to := self._push_address(env)):
                return "could not confirm the URL git pushes to (no remote of that name, or a push to a raw URL)"
            if pushed_to != url:
                return "could not list the heads: the push URL of the remote differs from the URL git passed"
        if not in_control_plane() and self._listed_at(url, env) != url:
            return (
                "could not list the heads at the URL git pushes to: a url.<base>.insteadOf or pushInsteadOf "
                "setting would send the listing to another repository"
            )
        return ""

    def reads(self, *, env: dict[str, str] | None = None) -> Callable[..., tuple[int, str]]:
        """``(returncode, stdout)`` git on the checkout whose ``ls-remote`` and ``fetch`` reach where the push goes.

        The remote's name stands for its push address, and a commit a fetch names by id comes back into the checkout.
        Both are refused while the fetch address names another repository, or while git would send them elsewhere than
        the push goes (:meth:`run`): what they list could vouch for commits the push sends.
        """
        local, split = replace_free_runner(self.checkout), functools.cache(self.split_addresses)

        def run(*argv: str) -> tuple[int, str]:
            verb = _verb(argv)
            if verb not in REMOTE_READS:
                return local(*argv)
            if refusal := split():
                logger.warning("git %s for %s was refused: %s", verb, self.checkout, refusal)
                return REFUSED_STATUS, ""
            done = self.run(
                [PUSH_REMOTE if word == self.remote else word for word in argv], env=env, timeout=REMOTE_READ_SECONDS
            )
            if (
                done.returncode == 0
                and verb == "fetch"
                and (ids := [word for word in argv if COMMIT_ID.fullmatch(word)])
            ):
                self.bring_back(*ids, timeout=REMOTE_READ_SECONDS)
            return done.returncode, done.stdout

        return run

    def default_tip(self) -> RemoteTip:
        """The default branch's tip as the push address lists it now, held here; none while the addresses split."""
        return remote_tip(self.reads(), self.remote)

    def branch_tip(self, branch: str, *, env: dict[str, str] | None = None) -> RemoteTip:
        """*branch*'s tip as the push address lists it now, held here; none while the addresses split."""
        return remote_tip(self.reads(env=env), self.remote, branch)

    def fetch_here(
        self,
        source: str,
        target: str,
        *,
        from_push: bool = False,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> CompletedProcess[str]:
        """``fetch <remote> +source:target``, with *target* in the checkout afterwards wherever the fetch ran."""
        refspec = f"+{source}:{target}"
        fetching = ["fetch", PUSH_REMOTE, refspec] if from_push else ["fetch", REMOTE, refspec]
        fetched = self.run(fetching, env=env, timeout=timeout)
        return self.bring_back(target, timeout=timeout) if fetched.returncode == 0 else fetched

    def local(self, ref: str) -> str:
        """The commit *ref* names in the checkout, held where :meth:`run` reads; ``""`` if none or refused."""
        found = run_allowed_to_fail(
            ["git", "-C", self.checkout, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"],
            expected_codes=None,
        )
        commit = found.stdout.strip() if found.returncode == 0 else ""
        if not (commit and in_control_plane()):
            return commit
        try:
            self._copy().mirror.fill(Path(self.checkout), commit)
        except MirrorRefusalError as exc:
            logger.warning("%s of %s could not be held in its copy: %s", ref, self.checkout, exc)
            return ""
        return commit

    def bring_back(self, *refs: str, timeout: float | None = None) -> CompletedProcess[str]:
        """Each ref of *refs*, as the copy holds it, into the checkout's ref of that name, and each commit id's objects.

        A no-op uncontained, where the git that fetched them ran in the checkout.
        """
        if not in_control_plane():
            return CompletedProcess(list(refs), 0, "", "")
        try:
            copy = self._copy()
            with copy.mirror.used() as path:
                fetch = ["fetch", "--quiet", "--no-tags", "--no-write-fetch-head", str(path)]
                argv = ["git", "-C", self.checkout, "-c", "protocol.file.allow=always", *fetch]
                wanted = (ref if COMMIT_ID.fullmatch(ref) else f"+{ref}:{ref}" for ref in refs)
                return self._start([*argv, *wanted], None, timeout)
        except MirrorRefusalError as exc:
            logger.warning("refs could not be brought back to %s: %s", self.checkout, exc)
            return CompletedProcess(list(refs), REFUSED_STATUS, "", str(exc))

    @contextmanager
    def held(self) -> Generator[Path | None]:
        """The copy's path while no fill or sweep can change it, or ``None`` uncontained; take no fill inside."""
        if not in_control_plane():
            yield None
            return
        with self._copy().mirror.used() as path:
            yield path

    def _pinned_remote(self, url: str, env: dict[str, str] | None) -> tuple[str, list[str], dict[str, str]] | None:
        name = f"teatree-{uuid4().hex}"
        values = {"url": url, "pushurl": url}
        prefix = f"remote.{self.remote}."
        keys = rf"^{re.escape(prefix)}(uploadpack|proxy|proxyauthmethod)$"
        settings = self._git_output("config", "--null", "--get-regexp", keys, env=env) or ""
        for item in settings.split("\0"):
            key, separator, value = item.partition("\n")
            if separator:
                values[key.removeprefix(prefix)] = value
        carried_env = dict(environ() if env is None else env)
        config = [*NO_CONFIGURED_PUSH_OPTIONS]
        for key, value in values.items():
            variable = f"{PUSH_REMOTE_ENV_PREFIX}{key.upper()}"
            carried_env[variable] = value
            config.extend(("--config-env", f"remote.{name}.{key}={variable}"))
        resolved = self._git_output(*config, "ls-remote", "--get-url", name, env=carried_env)
        return (name, config, carried_env) if resolved == url else None

    def push_destinations(self, *, env: dict[str, str] | None = None) -> tuple[str, ...]:
        if self.push_to is not None:
            return (self.push_to.url,)
        urls = self._git_output("remote", "get-url", "--all", "--push", self.remote, env=env)
        return tuple(dict.fromkeys(urls.splitlines())) if urls else ()

    def checked_push_url(self, *, env: dict[str, str] | None = None) -> str:
        if not (urls := self.push_destinations(env=env)):
            msg = f"the push destination of remote {self.remote!r} could not be established"
            raise MirrorRefusalError(msg)
        for url in urls:
            if refusal := RemoteRepository.push_refusal(url):
                raise MirrorRefusalError(refusal)
        if len(urls) != 1:
            msg = "the remote has multiple push destinations, so a single default branch cannot be judged"
            raise MirrorRefusalError(msg)
        if self._git_output("config", "--get-all", "push.pushOption", env=env) is not None:
            msg = "push.pushOption is configured; merge request actions require an explicit gate"
            raise MirrorRefusalError(msg)
        return urls[0]

    def push_url(self) -> str:
        """Where a push through this forge goes: the judged address once pinned, else git's push URL for the remote."""
        return self.push_to.url if self.push_to is not None else self._push_address(None)

    def push_address(self) -> ForgeAddress:
        """Where a push from the checkout's repository copy goes; refused as that push would be when no forge's."""
        return self._addresses()[1]

    def _addresses(self) -> tuple[ForgeAddress, ForgeAddress]:
        if self.push_to is not None:
            return self.push_to, self.push_to
        if not (url := self._config(f"remote.{self.remote}.url")):
            msg = f"no address of remote {self.remote} could be read from {self.checkout}"
            raise MirrorRefusalError(msg)
        fetch = ForgeAddress.from_url(url)
        pushurl = self._config(f"remote.{self.remote}.pushurl")
        return fetch, ForgeAddress.from_url(pushurl) if pushurl else fetch

    def _copy(self) -> _Copy:
        fetch, push = self._addresses()
        return _Copy(Mirror(MirrorRoot.establish(), fetch.name), fetch, push)

    def _config(self, key: str) -> str:
        return self._git_output("config", "--get", key) or ""

    def _push_address(self, env: dict[str, str] | None) -> str:
        return self._git_output("remote", "get-url", "--push", self.remote, env=env) or ""

    def _push_remote_here(self) -> str:
        """What ``PUSH_REMOTE`` stands for in the checkout: its ``pushurl``, else the remote's name and own config."""
        return self._config(f"remote.{self.remote}.pushurl") or self.remote

    def _listed_at(self, target: str, env: dict[str, str] | None) -> str:
        """Where git sends a listing at *target*, a remote's name or a URL, once its rewrites apply."""
        return self._git_output("ls-remote", "--get-url", target, env=env) or ""

    def _git_output(self, *args: str, env: dict[str, str] | None = None) -> str | None:
        """What git prints for *args* in the checkout, or ``None`` when it fails."""
        read = run_allowed_to_fail(["git", "-C", self.checkout, *args], expected_codes=None, env=env)
        return read.stdout.strip() if read.returncode == 0 else None

    def _in_copy(self, words: list[str], copy: _Copy) -> list[str]:
        index = _index(words)
        verb = words[index] if index is not None else ""
        if refused := sorted(REFUSED_IN_COPY & {word.partition("=")[0] for word in words}):
            msg = f"git {verb} {' '.join(refused)} has no meaning in a repository copy"
            raise MirrorRefusalError(msg)
        addresses = {REMOTE: copy.push.url if verb == "push" else copy.fetch.url, PUSH_REMOTE: copy.push.url}
        words = [addresses.get(word, word) for word in words]
        if verb == "fetch" and index is not None:
            refmap = [] if any(w.startswith("--refmap") for w in words) else [self._refmap()]
            return [*words[: index + 1], *FETCH_INTO_COPY, *refmap, *words[index + 1 :]]
        if verb == "push" and index is not None:
            return self._push_words(words, index)
        return words

    def _refmap(self) -> str:
        return f"--refmap=+{BRANCHES}*:refs/remotes/{self.remote}/*"

    def _push_words(self, words: list[str], index: int) -> list[str]:
        options = [word for word in words[index + 1 :] if word.startswith("-") and word not in UPSTREAM_FLAGS]
        targets = [word for word in words[index + 1 :] if not word.startswith("-")]
        refspecs = [self._sent(spec) for spec in targets[1:]]
        leases = [self._lease(spec) for spec in refspecs] if LEASE in options else []
        options = [word for word in options if word != LEASE]
        return [*words[: index + 1], *options, *leases, *targets[:1], *refspecs]

    def _sent(self, spec: str) -> str:
        """A refspec whose source names a checkout ref or commit, sent as that commit, held in the copy first."""
        force, source, separator, target = spec.startswith("+"), *spec.lstrip("+").partition(":")
        if not separator:
            target = source
        if not source:
            return spec
        commit = self.local(source)
        if COMMIT_ID.fullmatch(source) and not commit:
            return spec  # a claim commit lives in its operation's own object directory, never in the checkout
        if not commit:
            msg = f"{source} names no commit of {self.checkout} that its copy holds"
            raise MirrorRefusalError(msg)
        target = target if target.startswith("refs/") else f"{BRANCHES}{target.removeprefix('refs/heads/')}"
        return f"{'+' * force}{commit}:{target}"

    def _lease(self, spec: str) -> str:
        """The lease git would take from the checkout's tracking ref, spelled out: the copy has no tracking refs."""
        target = spec.partition(":")[2]
        tracking = f"refs/remotes/{self.remote}/{target.removeprefix(BRANCHES)}"
        found = run_allowed_to_fail(
            ["git", "-C", self.checkout, "rev-parse", "--verify", "--quiet", "--end-of-options", tracking],
            expected_codes=None,
        )
        expected = found.stdout.strip() if found.returncode == 0 else ""
        return f"{LEASE}={target}:{expected if COMMIT_ID.fullmatch(expected) else ''}"

    def _upstream_back(self, words: Sequence[str]) -> None:
        """What ``--set-upstream`` writes in the checkout after a push: the tracking ref and the branch's remote."""
        for spec in (word for word in words if ":" in word and not word.startswith("-")):
            commit, _separator, target = spec.lstrip("+").partition(":")
            if not (COMMIT_ID.fullmatch(commit) and target.startswith(BRANCHES)):
                continue
            branch = target.removeprefix(BRANCHES)
            for argv in (
                ["update-ref", f"refs/remotes/{self.remote}/{branch}", commit],
                ["config", f"branch.{branch}.remote", self.remote],
                ["config", f"branch.{branch}.merge", target],
            ):
                run_allowed_to_fail(["git", "-C", self.checkout, *argv], expected_codes=None)

    @staticmethod
    def _start(argv: Sequence[str], env: dict[str, str] | None, timeout: float | None) -> CompletedProcess[str]:
        if timeout is None:
            return run_allowed_to_fail(argv, expected_codes=None, env=env)
        return run_bounded_group(argv, expected_codes=None, env=env, timeout=timeout)


def _index(words: Sequence[str]) -> int | None:
    found = verb_index(["git", *words])
    return None if found is None else found - 1


def _verb(words: Sequence[str]) -> str:
    index = _index(words)
    return words[index] if index is not None else ""
