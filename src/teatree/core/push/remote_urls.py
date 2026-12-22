"""A remote's fetch and push urls, whether one embeds a credential, and the forge whose token a push to it uses."""

from dataclasses import dataclass
from typing import Self
from urllib.parse import urlsplit

from teatree.utils.forge import forge_from_remote
from teatree.utils.git_run import run as git_read

#: Userinfo prefixes that identify a forge token embedded in a remote URL. A bare
#: ``https://<user>@host`` is a legitimate (non-secret) remote and is left alone;
#: only a password component or one of these prefixes marks a URL as secret-bearing.
_FORGE_TOKEN_PREFIXES: tuple[str, ...] = (
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
    "github_pat_",
    "glpat-",
    "glptt-",
)


def remote_url_embeds_credential(url: str) -> bool:
    """Whether *url* carries a secret in its userinfo (a password or a forge token).

    An scp-style SSH remote (``git@host:owner/repo.git``) has no userinfo to
    ``urlsplit``, so it is never flagged; a URL malformed enough to make
    ``urlsplit`` raise carries no parseable userinfo either.
    """
    try:
        parts = urlsplit(url)
        password = parts.password
        username = parts.username or ""
    except ValueError:
        return False
    if password is not None:
        return True
    return username.startswith(_FORGE_TOKEN_PREFIXES)


@dataclass(frozen=True)
class RemoteUrls:
    """A remote's fetch and push urls, which ``remote.<name>.pushurl`` can divorce.

    Both matter, for different reasons: the PUSH url is where the branch actually
    goes and therefore the only endpoint whose answer verifies anything, while a
    credential embedded in EITHER persists in ``.git/config`` and outlives the session.
    ``get-url --push`` falls back to the fetch url when no ``pushurl`` is set.
    """

    fetch: str
    push: str

    @classmethod
    def read(cls, *, repo: str, remote: str) -> Self:
        fetch = git_read(repo=repo, args=["remote", "get-url", remote])
        push = git_read(repo=repo, args=["remote", "get-url", "--push", remote]) if fetch else ""
        return cls(fetch=fetch, push=push)

    @property
    def embeds_credential(self) -> bool:
        return any(remote_url_embeds_credential(url) for url in (self.fetch, self.push))

    @property
    def credential_forge(self) -> str:
        return credential_forge_of(self.push or self.fetch)


def credential_forge_of(url: str) -> str:
    """The forge whose routed token a push to *url* uses; a forge token is only ever sent over https."""
    return forge_from_remote(url) if url.lower().startswith("https://") else ""
