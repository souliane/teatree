"""Every credential-bearing name in the worker's HOME is protected, and a new one that is not fails this test.

The fixture is a names-only listing taken from the real worker container (see its header). The protected set has to
cover each name in it, or the name is listed here as harmless on purpose, so a new credential-looking file in the
image shows up as a failing test, not as a quiet hole.
"""

import re
from pathlib import Path

import pytest

from teatree.agents.coordinator_path_rules import ProtectedPaths

_LISTING = Path(__file__).parent / "fixtures" / "worker_home_credential_names.txt"
#: Names in the listing that carry no credential and are readable on purpose.
HARMLESS = frozenset(
    {".agents", ".config", ".local", ".local/state/gh/device-id", "teatree", "teatree-deploy", "workspace"}
)
#: What a credential looks like by its name, wherever it sits.
CREDENTIAL_LOOKING = re.compile(
    r"(?i)(^|/)(auth\.json|\.?netrc|_netrc|\.git-credentials|\.pgpass|\.npmrc|\.pypirc|\.token_seed|\.gitconfig"
    r"|\.?credentials(\.json)?|hosts\.yml|master\.key|id_(rsa|dsa|ecdsa|ed25519)|token\.json|tokens\.json|secrets\.(json|ya?ml|toml)"
    r"|[\w.-]*[-_.](token|secret)s?(\.\w+)?|[\w.-]*\.(key|kbx|p12|pfx|jks|kdbx|keystore)|S\.gpg-agent[\w.]*"
    r"|trustdb\.gpg|[\w.-]*\.sqlite3?(-wal|-shm)?)$"
)


def _names() -> list[str]:
    return [line for line in _LISTING.read_text().splitlines() if line and not line.startswith("#")]


@pytest.fixture
def protected(tmp_path: Path) -> ProtectedPaths:
    return ProtectedPaths(workdir=tmp_path / "work", home=tmp_path / "userdir")


@pytest.mark.parametrize("name", [name for name in _names() if name not in HARMLESS])
def test_every_name_in_the_workers_home_is_protected(name: str, protected: ProtectedPaths) -> None:
    assert protected.reason(f"~/{name}") is not None, name


def test_the_listing_still_holds_the_files_the_review_found_readable() -> None:
    names = set(_names())

    assert {".codex/auth.json", ".codex/.docker/.token_seed"} <= names
    assert ".gnupg/private-keys-v1.d" in names


def test_a_harmless_name_is_not_credential_looking() -> None:
    assert [name for name in HARMLESS if CREDENTIAL_LOOKING.search(name)] == []


def test_a_credential_looking_file_in_a_scanned_tree_that_is_not_protected_is_found(tmp_path: Path) -> None:
    home = tmp_path / "userdir"
    for path in (".config/newtool/auth.json", ".somecli/credentials", ".config/other/token.json", "bin/run.sh"):
        (home / path).parent.mkdir(parents=True, exist_ok=True)
        (home / path).write_text("x")
    protected = ProtectedPaths(workdir=tmp_path / "work", home=home)

    unprotected = sorted(
        str(path.relative_to(home))
        for path in home.rglob("*")
        if path.is_file()
        and CREDENTIAL_LOOKING.search(str(path.relative_to(home)))
        and protected.reason(str(path)) is None
    )

    assert unprotected == []
