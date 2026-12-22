"""Where a git remote points, read in one parse and without network access.

A scheme remote is read by :func:`urllib.parse.urlsplit`, an SSH remote in its scp form ``[user@]host:path``,
and a dotless SSH host alias resolves through ``ssh -G``. An address whose authority holds more than one ``@``,
or that carries a query or a fragment, names nothing: its host and its repository could be read from different
parts of it.
"""

from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

from teatree.hooks._ssh_alias import is_canonical_host, ssh_alias_hostname

#: The schemes git sends to the host the URL names; ``file`` and any other scheme name no network host.
NETWORK_SCHEMES: Final = frozenset({"https", "http", "ssh", "git", "git+ssh", "ssh+git"})


@dataclass(frozen=True, slots=True)
class RemoteAddress:
    host: str
    path: str

    @property
    def slug(self) -> str:
        return f"{self.host}/{self.path}" if self.path else self.host


def network_address(url: str) -> RemoteAddress | None:
    """The host and repository path a network remote names; ``None`` for a local path or an address naming nothing."""
    cleaned = _cleaned(url)
    if not _is_network_form(cleaned) or _ambiguous(cleaned):
        return None
    return _scheme_address(cleaned) if "://" in cleaned else _scp_address(cleaned)


def slug_for_remote_url(url: str) -> str:
    """Normalize a remote to ``host/owner/repo`` without network access.

    HTTP(S) and SSH URLs lose scheme, userinfo, port, trailing slash and ``.git``.
    SCP-style paths lose a leading slash. A dotless SSH Host alias is resolved
    through ``ssh -G`` (which reads Include, wildcard Host and Match); an unresolved alias returns ``""`` so visibility
    remains UNKNOWN rather than assigning it the wrong forge host. A URL that reaches no network host
    (``file:///srv/repo``) has no slug, and a local path keeps its verbatim form, so a local path is never turned
    into an ``owner/repo`` some forge would be asked about.
    """
    cleaned = _cleaned(url).lower()
    if not _is_network_form(cleaned):
        return cleaned
    address = network_address(cleaned)
    return address.slug if address else ""


def _cleaned(url: str) -> str:
    text = url.strip().rstrip("/")
    return text[: -len(".git")] if text.lower().endswith(".git") else text


def _is_network_form(cleaned: str) -> bool:
    return "://" in cleaned or (":" in cleaned and "/" not in cleaned.partition(":")[0])


def _ambiguous(cleaned: str) -> bool:
    authority = cleaned.split("://", 1)[1].split("/", 1)[0] if "://" in cleaned else cleaned.partition(":")[0]
    return "?" in cleaned or "#" in cleaned or authority.count("@") > 1


def _scheme_address(url: str) -> RemoteAddress | None:
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return None
    return RemoteAddress(host, parts.path.strip("/")) if host and parts.scheme in NETWORK_SCHEMES else None


def _scp_address(cleaned: str) -> RemoteAddress | None:
    host, _, path = cleaned.partition(":")
    named = host.rsplit("@", 1)[-1].lower()
    resolved = named if is_canonical_host(named) else ssh_alias_hostname(named)
    return RemoteAddress(resolved, path.lstrip("/")) if resolved else None
