"""A real git checkout whose head commit changes files, and the base commit the diff gate reads it against."""

import subprocess
from dataclasses import dataclass
from pathlib import Path

_IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@example.com")


@dataclass(frozen=True, slots=True)
class ChangedCheckout:
    path: Path
    base: str
    head: str


def checkout_with_a_change(root: Path, name: str, *changed: str) -> ChangedCheckout:
    checkout = root / name
    checkout.mkdir(parents=True)
    _git(checkout, "init", "-q", "-b", "main")
    base = _commit(checkout, "README.md")
    return ChangedCheckout(checkout, base, _commit(checkout, *changed))


def _commit(checkout: Path, *relatives: str) -> str:
    for relative in relatives:
        target = checkout / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(relative, encoding="utf-8")
    _git(checkout, "add", ".")
    _git(checkout, "commit", "-q", "-m", ", ".join(relatives))
    return _git(checkout, "rev-parse", "HEAD")


def _git(checkout: Path, *args: str) -> str:
    done = subprocess.run(["git", *_IDENTITY, "-C", str(checkout), *args], check=True, capture_output=True, text=True)
    return done.stdout.strip()
