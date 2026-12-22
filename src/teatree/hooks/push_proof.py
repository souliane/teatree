"""A one-time proof that ``t3 push`` vetted a push the git guard would otherwise refuse.

Stdlib only: the guard runs without site-packages. The proof is a file in the guard's own home, the one place the
guard already trusts for its global git configuration, so nothing the caller's environment says can stand in for it.
"""

import hashlib
import os
import pwd
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final

PROOF_DIRECTORY: Final = ".t3-push-proofs"
PROOF_LIFETIME_SECONDS: Final = 600
CI_SKIP_REQUIRED: Final = "ci.skip required"
CI_SKIP_OPTIONAL: Final = "ci.skip optional"
CARRIED: Final = "carried branch"
_PRIVATE: Final = 0o077


def account_home() -> Path:
    return Path(pwd.getpwuid(os.geteuid()).pw_dir)


def _name(*bound: str) -> str:
    return hashlib.sha256("\0".join(bound).encode()).hexdigest()


def _ours(info: os.stat_result, kind: Callable[[int], bool]) -> bool:
    return kind(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & _PRIVATE


def _trusted_directory(directory: Path) -> bool:
    try:
        return _ours(os.lstat(directory), stat.S_ISDIR)
    except OSError:
        return False


def _purge(directory: Path) -> None:
    for entry in os.scandir(directory):
        if time.time() - entry.stat(follow_symlinks=False).st_mtime > PROOF_LIFETIME_SECONDS:
            Path(entry.path).unlink(missing_ok=True)


def _leave(home: Path, name: str, said: str) -> None:
    directory = home / PROOF_DIRECTORY
    directory.mkdir(mode=0o700, exist_ok=True)
    if not _trusted_directory(directory):
        msg = f"{directory} is not a private directory of this account"
        raise OSError(msg)
    _purge(directory)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
    with os.fdopen(os.open(directory / name, flags, 0o600), "w") as proof:
        proof.write(said)


def _take(home: Path, name: str, serves: Callable[[str], bool]) -> bool:
    directory = home / PROOF_DIRECTORY
    if not _trusted_directory(directory):
        return False
    path = directory / name
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW)) as proof:
            info = os.fstat(proof.fileno())
            said = proof.read()
        if not _ours(info, stat.S_ISREG) or time.time() - info.st_mtime > PROOF_LIFETIME_SECONDS or not serves(said):
            return False
        path.unlink()
    except OSError:
        return False
    return True


def mint(home: Path, *, ref: str, sha: str, ci_skip: bool) -> None:
    """Leave one proof for exactly this destination ref and commit; the push must carry ``ci.skip`` when *ci_skip*."""
    _leave(home, _name(ref, sha), CI_SKIP_REQUIRED if ci_skip else CI_SKIP_OPTIONAL)


def claim(home: Path, *, ref: str, sha: str, ci_skip: bool) -> bool:
    """Use the proof once; one that requires ``ci.skip`` serves only a push that carries it."""
    return _take(home, _name(ref, sha), lambda said: said == CI_SKIP_OPTIONAL or (said == CI_SKIP_REQUIRED and ci_skip))


def mint_carried(home: Path, *, address: str, ref: str, sha: str) -> None:
    """Leave one proof that *ref* at *address* (``host/project``) may fast-forward to *sha* outside the namespace."""
    _leave(home, _name(CARRIED, address, ref, sha), CARRIED)


def claim_carried(home: Path, address: str, ref: str, sha: str) -> bool:
    return _take(home, _name(CARRIED, address, ref, sha), lambda said: said == CARRIED)
