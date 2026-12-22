"""Refuse a push to a declared bot namespace under a credential or a commit identity that is not the factory's own.

``python -m teatree.hooks.bot_push_gate --verify-ambient`` checks the ambient GitLab token is a declared bot's.
"""

import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from teatree.config import cold_reader
from teatree.hooks._forge_tool import GITHUB, GITLAB, forge_and_repo_path, host_of_slug
from teatree.hooks._repo_visibility import slug_for_remote_url
from teatree.hooks.commit_objects import new_commits
from teatree.hooks.foreign_mr_cli import DERIVED_IDENTITIES_KEY
from teatree.hooks.forge_account import PROBE_TIMEOUT_SECONDS, login_of
from teatree.hooks.remote_holds import remote_holdings
from teatree.utils.git_forge import ForgeGit
from teatree.utils.run import TimeoutExpired, run_allowed_to_fail

_ZERO = "0" * 40
_COMMIT_FIELDS = 4


class BotIdentityUnreadableError(RuntimeError):
    pass


class CommitSigner(Protocol):
    __slots__ = ()

    def signs(self, name: str, email: str) -> bool: ...


# Whose commits a bot's namespace takes; ``None`` is the namespace's own bot login.
type SignerLookup = Callable[[], CommitSigner | None]


@dataclass(frozen=True, slots=True)
class BotRepo:
    slug: str
    host: str
    forge: str
    repo_path: str
    login: str


def _git(repo: Path, *args: str, stdin: str = "") -> str | None:
    try:
        result = run_allowed_to_fail(
            ["git", *args],
            cwd=repo,
            stdin_text=stdin,
            timeout=PROBE_TIMEOUT_SECONDS,
            expected_codes=None,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"},
        )
    except (OSError, TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def _credential_login(forge: str, host: str, remote_url: str, token: str = "", *, repo: Path | None = None) -> str:
    parsed = urlsplit(remote_url)
    if parsed.scheme != "https" or parsed.hostname != host or parsed.password is not None:
        return ""
    if not token:
        username = f"username={parsed.username}\n" if parsed.username else ""
        credential_input = f"protocol=https\nhost={host}\n{username}path={parsed.path.lstrip('/')}\n\n"
        credentials = _git(repo or Path.cwd(), "credential", "fill", stdin=credential_input)
        if credentials is None:
            return ""
        fields = dict(line.split("=", 1) for line in credentials.splitlines() if "=" in line)
        token = fields.get("password", "")
    if not token:
        return ""
    try:
        return login_of(forge, host, token)
    except (OSError, HTTPException, ValueError):
        return ""


def _bot_email(email: str, login: str) -> bool:
    local = email.partition("@")[0].casefold()
    if local.partition("+")[0].isdigit():
        local = local.partition("+")[2]
    return local == login


@dataclass(frozen=True, slots=True)
class _BotLogin:
    login: str

    def signs(self, name: str, email: str) -> bool:
        return name.casefold() == self.login and _bot_email(email, self.login)

    def __str__(self) -> str:
        return f"the bot login {self.login}, with an address whose local part is {self.login} or <id>+{self.login}"


def _expected_signer(signer: SignerLookup, target: BotRepo) -> CommitSigner:
    declared = signer()
    return _BotLogin(target.login) if declared is None else declared


def _signed_commit(repo: Path, sha: str, signer: CommitSigner) -> bool:
    raw = _git(repo, "show", "-s", "--format=%an%x00%ae%x00%cn%x00%ce", sha)
    if raw is None:
        return False
    identity = raw.strip().split("\x00")
    if len(identity) != _COMMIT_FIELDS:
        return False
    author, author_email, committer, committer_email = identity
    return signer.signs(author, author_email) and signer.signs(committer, committer_email)


def _signed_proposed_commit(repo: Path, signer: CommitSigner) -> bool:
    for role in ("AUTHOR", "COMMITTER"):
        raw = _git(repo, "var", f"GIT_{role}_IDENT")
        if raw is None:
            return False
        name, separator, rest = raw.strip().rpartition(" <")
        if not separator or not signer.signs(name, rest.partition(">")[0]):
            return False
    return True


def _bot_logins(host: str) -> frozenset[str] | None:
    reading = cold_reader.read_setting_confirmed(DERIVED_IDENTITIES_KEY)
    if not reading.readable or (reading.value is not None and not isinstance(reading.value, dict)):
        return None
    declared = (reading.value or {}).get(host)
    if declared is None:
        return frozenset()
    if not isinstance(declared, list) or not all(isinstance(item, str) for item in declared):
        return None
    return frozenset(item.strip().casefold() for item in declared if item.strip())


def bot_repo_for(remote_url: str) -> BotRepo | None:
    slug = slug_for_remote_url(remote_url)
    host = host_of_slug(slug)
    forge, repo_path = forge_and_repo_path(slug)
    if not host or forge not in {GITHUB, GITLAB}:
        return None
    bot_logins = _bot_logins(host)
    if bot_logins is None:
        message = "bot identity configuration could not be read"
        raise BotIdentityUnreadableError(message)
    login = repo_path.partition("/")[0].casefold()
    if login not in bot_logins:
        return None
    return BotRepo(slug=slug, host=host, forge=forge, repo_path=repo_path, login=login)


def _new_commit_error(
    repo: Path, slug: str, updates: list[tuple[str, str]], held: Sequence[str], *, signer: CommitSigner
) -> str:
    """The first commit of *updates* the remote does not hold yet that *signer* did not sign."""
    for local_sha, _ in updates:
        commits = new_commits(repo, local_sha, held)
        if commits is None:
            return f"the new commits for bot-owned {slug} could not be read"
        for sha in commits:
            if not _signed_commit(repo, sha, signer):
                return (
                    f"a push to bot-owned {slug} carries a commit ({sha[:12]}) not authored and committed as {signer}"
                )
    return ""


def bot_push_error(  # noqa: PLR0913  # gate-relax[complexity_suppression]: one push: repository, remote, refs, and who signs and sends it.
    *,
    repo: Path,
    remote: tuple[str, str],
    refs: tuple[list[tuple[str, str]], bool],
    signer: SignerLookup,
    token: str = "",
    forge: ForgeGit | None = None,
) -> str:
    """Why the push to *remote*, a (name, URL) pair, may not go; *signer* is asked only once the target is a bot's."""
    remote_name, remote_url = remote
    updates, synthesized = refs
    if not updates:
        return ""
    try:
        target = bot_repo_for(remote_url)
    except BotIdentityUnreadableError as exc:
        return str(exc)
    if target is None:
        return ""

    login = _credential_login(target.forge, target.host, remote_url, token, repo=repo).casefold()
    if login != target.login:
        return f"a push to bot-owned {target.slug} requires a verified bot credential"
    credential_env = {"GH_TOKEN" if target.forge == GITHUB else "GITLAB_TOKEN": token} if token else None
    reported = () if synthesized else tuple(remote_sha for _, remote_sha in updates if remote_sha != _ZERO)
    holdings = remote_holdings(
        repo,
        remote_url=remote_url,
        remote_name=remote_name,
        reported_shas=reported,
        env_override=credential_env,
        forge=forge,
    )
    slug = slug_for_remote_url(remote_url)
    return _new_commit_error(repo, slug, updates, holdings.tips, signer=_expected_signer(signer, target))


def bot_proposed_commit_error(repo: Path, remote_url: str, *, signer: SignerLookup) -> str:
    try:
        target = bot_repo_for(remote_url)
    except BotIdentityUnreadableError as exc:
        return str(exc)
    if target is None or _signed_proposed_commit(repo, expected := _expected_signer(signer, target)):
        return ""
    return f"a commit for bot-owned {target.slug} must be authored and committed as {expected}"


def ambient_bot_credential_error() -> str:
    token = os.environ.get("GITLAB_TOKEN", "")
    if not token:
        return ""
    try:
        host = urlsplit(os.environ.get("GITLAB_URL", "https://gitlab.com")).hostname or ""
    except ValueError:
        host = ""
    if not host:
        return "ambient GitLab token has no readable forge host"
    declared = _bot_logins(host)
    if not declared:
        return "ambient GitLab token has no readable declared bot identity"
    authenticated = _credential_login(GITLAB, host, f"https://{host}/", token).casefold()
    if authenticated not in declared:
        return "ambient GitLab token is not a verified bot credential"
    return ""


def main(argv: list[str] | None = None) -> int:
    if (sys.argv[1:] if argv is None else argv) != ["--verify-ambient"]:
        sys.stderr.write("usage: python -m teatree.hooks.bot_push_gate --verify-ambient\n")
        return 2
    if error := ambient_bot_credential_error():
        sys.stderr.write(f"refuse: {error}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
