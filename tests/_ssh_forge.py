"""A local folder Git reaches over SSH at a forge address, so a clone's origin names its real project."""

import shlex
import sys
from pathlib import Path

from tests._forge_rules_git_kit import REAL_GIT

_TRANSPORT = """import os, shlex, sys
git, root, remote = sys.argv[1:4]
service, path = shlex.split(sys.argv[-1])
if service not in {"git-upload-pack", "git-receive-pack"}:
    sys.exit(1)
if not remote:
    base = os.path.realpath(root)
    remote = os.path.realpath(os.path.join(base, path.lstrip("/")))
    if os.path.commonpath([base, remote]) != base:
        sys.exit(1)
os.execv(git, [git, service.removeprefix("git-"), remote])
"""


def ssh_forge_config(root: Path, *, remote: Path | None = None) -> dict[str, str]:
    """Git config serving ``git@<any host>:<slug>.git`` from ``root/<slug>.git``, or every address from *remote*."""
    transport = root / "ssh-transport.py"
    transport.write_text(_TRANSPORT, encoding="utf-8")
    command = shlex.join([sys.executable, str(transport), REAL_GIT, str(root), str(remote or "")])
    return {"core.sshCommand": command, "ssh.variant": "ssh"}


def ssh_forge_env(root: Path, *, remote: Path | None = None) -> dict[str, str]:
    """:func:`ssh_forge_config` as environment, for git a test runs with the inherited ``GIT_*`` variables."""
    config = ssh_forge_config(root, remote=remote)
    return {"GIT_SSH_COMMAND": config["core.sshCommand"], "GIT_SSH_VARIANT": config["ssh.variant"]}
