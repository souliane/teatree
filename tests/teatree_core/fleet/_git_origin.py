"""Local bare-git-origin fixtures shared by the fleet-claim wiring tests.

A ``file://`` push against a ``git init --bare`` origin exercises the same
receive-pack ref transaction (server-side CAS) as a GitHub push, with no network.
Not a test module — no ``test_`` prefix, so pytest never collects it.
"""

import os
import subprocess
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

from teatree.instance_id import instance_id

_GITLAB_ORIGIN_URL = "https://gitlab.com/souliane/teatree.git"
_REMOTE_VERBS = ("push", "fetch", "ls-remote")

FIXTURE_IDENTITY = (
    "-c",
    "user.name=teatree-fixture",
    "-c",
    "user.email=teatree-fixture@users.noreply.github.com",  # privacy-scan:allow placeholder noreply fixture identity
)


def _run(*args: str) -> str:
    cmd = ["git", *args]
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()


def git(repo: Path, *args: str) -> str:
    return _run("-C", str(repo), *args)


def empty_tree(repo: Path) -> str:
    return git(repo, "hash-object", "-t", "tree", "-w", "/dev/null")


def init_bare(path: Path) -> Path:
    """A bare origin whose default branch ``main`` holds one root commit, as every forge repo does."""
    _run("init", "--bare", "-q", str(path))
    git(path, "symbolic-ref", "HEAD", "refs/heads/main")
    root = git(path, *FIXTURE_IDENTITY, "commit-tree", empty_tree(path), "-m", "root")
    git(path, "update-ref", "refs/heads/main", root)
    return path


def _credential_check(token: str, on_match: str) -> str:
    return (
        f'#!/bin/sh\n[ "$GITLAB_TOKEN" = "{token}" ] && {on_match}\n'
        'echo "credential refused: ${GITLAB_TOKEN:-none}" >&2\nexit 1\n'
    )


def require_credential(bare: Path, token: str) -> Path:
    """Make *bare* refuse every ref update whose pusher did not carry ``GITLAB_TOKEN=<token>``.

    A ``file://`` receive-pack inherits the pusher's environment, so the credential a
    claim hands git is exactly what this pre-receive hook sees.
    """
    hook = bare / "hooks" / "pre-receive"
    hook.write_text(_credential_check(token, "exit 0"), encoding="utf-8")
    hook.chmod(0o755)
    return bare


@contextmanager
def as_a_forge_remote(client: Path, bare: Path, *, url: str = _GITLAB_ORIGIN_URL) -> Generator[None]:
    """Make *client*'s ``origin`` identify the forge while the git that talks to it reaches *bare*.

    ``git remote get-url`` expands ``insteadOf``, so a plain redirect would make the forge read the local path.
    """
    git(client, "remote", "set-url", "origin", url)
    redirect = {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.{bare}.insteadOf",
        "GIT_CONFIG_VALUE_0": url,
    }
    real_popen = subprocess.Popen

    def popen(cmd: list[str], *, env: Mapping[str, str] | None = None, **kwargs: Any) -> subprocess.Popen[str]:
        if str(client) in cmd and "--get-url" not in cmd and any(verb in cmd for verb in _REMOTE_VERBS):
            env = {**(os.environ if env is None else env), **redirect}
        return real_popen(cmd, env=env, **kwargs)

    with patch("subprocess.Popen", side_effect=popen):
        yield


def init_client(client_dir: Path, bare: Path) -> Path:
    _run("init", "-q", "-b", "main", str(client_dir))
    git(client_dir, "remote", "add", "origin", f"file://{bare}")
    if bare.exists():
        git(client_dir, "fetch", "-q", "origin")
    return client_dir


def private_origin(tmp: Path, token: str) -> tuple[Path, Path]:
    """A bare origin and a client that refuse every push, ls-remote and fetch without ``GITLAB_TOKEN=<token>``.

    A ``file://`` read is served by the client's ``remote.origin.uploadpack``, so gating it models a private repo.
    """
    bare = require_credential(init_bare(tmp / "origin.git"), token)
    client = init_client(tmp / "client", bare)
    upload_pack = client / ".git" / "upload-pack-requiring-credential"
    upload_pack.write_text(_credential_check(token, 'exec git upload-pack "$@"'), encoding="utf-8")
    upload_pack.chmod(0o755)
    git(client, "config", "remote.origin.uploadpack", str(upload_pack))
    return bare, client


def run_before_upload_pack(client: Path, commands: Mapping[int, str]) -> None:
    """Run each command just before *client*'s read of its origin with that number: ref writes racing those reads."""
    counter = client / ".git" / "upload-pack-calls"
    wrapper = client / ".git" / "upload-pack-racing-a-write"
    races = "".join(f'[ "$n" = {call} ] && {command}\n' for call, command in commands.items())
    wrapper.write_text(
        f'#!/bin/sh\nn=$(( $(cat "{counter}" 2>/dev/null || echo 0) + 1 ))\necho "$n" > "{counter}"\n'
        f'{races}exec git upload-pack "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    git(client, "config", "remote.origin.uploadpack", str(wrapper))


@contextmanager
def as_other_instance(data_home: Path) -> Generator[None]:
    """Act as a separate teatree installation: ``instance_id()`` resolves its own machine data dir."""
    with patch.dict(os.environ, {"XDG_DATA_HOME": str(data_home)}):
        yield


@contextmanager
def as_twin_instance(data_home: Path) -> Generator[None]:
    """Act as a separate installation that shares this one's ``instance_id`` but not its ledger."""
    ours = instance_id()
    twin_dir = data_home / "teatree"
    twin_dir.mkdir(parents=True, exist_ok=True)
    (twin_dir / "instance_id").write_text(ours, encoding="utf-8")
    with as_other_instance(data_home):
        assert instance_id() == ours
        yield


def ref_sha(bare: Path, ref: str) -> str:
    return git(bare, "for-each-ref", "--format=%(objectname)", ref).strip()


def init_with_origin(path: Path, origin_url: str) -> Path:
    """A git repo with ``origin`` set to *origin_url* (unreachable is fine — only its slug is read)."""
    _run("init", "-q", str(path))
    git(path, "remote", "add", "origin", origin_url)
    return path
