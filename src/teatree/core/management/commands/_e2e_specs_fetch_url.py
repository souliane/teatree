"""The URL a specs clone fetches from: its configured remote, or the HTTPS form where this host has no ssh identity."""

import os
import shutil
from pathlib import Path

#: The explicit-scheme ssh remote spelling, alongside the scp-like ``git@host:path``.
_SSH_SCHEME = "ssh://"


def fetchable_url(url: str) -> str:
    """The configured URL, or its HTTPS form on a host that cannot authenticate over ssh.

    A container venue runs git with an HTTPS credential helper (the image's Dockerfile,
    ``git config --system``) fed by ``GITLAB_TOKEN``, and carries no key material at
    all. An ssh-form remote consults neither, so git dies on "Host key verification
    failed" while the same repo is one Authorization header away over HTTPS. The
    predicate is the IDENTITY, never the binary: the image ships ``ssh`` as a
    transitive package dependency and still has no ``~/.ssh``, which is exactly the
    venue this rewrite exists for. A host holding a key keeps its configured remote,
    so a developer laptop and CI behave as before.
    """
    host, path = _split_ssh_url(url)
    if host is None or _ssh_identity_available():
        return url
    return f"https://{host}/{path}"


def _split_ssh_url(url: str) -> tuple[str | None, str]:
    """``(host, path)`` for either ssh spelling, ``(None, "")`` for any other scheme."""
    if url.startswith("git@"):
        host, _, path = url.partition(":")
        return host.removeprefix("git@"), path
    if url.startswith(_SSH_SCHEME):
        authority, _, path = url.removeprefix(_SSH_SCHEME).partition("/")
        return authority.rpartition("@")[2], path
    return None, ""


def _ssh_identity_available() -> bool:
    """Whether this host can actually authenticate over ssh — a client AND an identity.

    ``shutil.which("ssh")`` alone answers the wrong question: a venue can have the
    binary and no key.
    """
    if not shutil.which("ssh"):
        return False
    if os.environ.get("SSH_AUTH_SOCK"):
        return True
    ssh_dir = Path.home() / ".ssh"
    return any(ssh_dir.glob("id_*")) or (ssh_dir / "config").is_file()
