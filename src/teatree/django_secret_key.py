"""The Django signing key's one home: the variable that carries it, the file init writes once, and that writer.

Imports nothing Django: init runs ``python -m teatree.django_secret_key ensure`` before any settings can load.
"""

import os
import secrets
import sys
from collections.abc import Sequence
from pathlib import Path

from teatree.paths import DATA_DIR

KEY_VARIABLE = "FACTORY_SECRET_KEY"
KEY_FILE = DATA_DIR / "django-secret-key"
_KEY_BYTES = 48
EX_BAD_CALL = 2


def stored_key(path: Path = KEY_FILE) -> str:
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def ensure_key_file(path: Path = KEY_FILE) -> bool:
    """Write a fresh key when the file holds none; a key once written is never replaced. True when one was written."""
    if stored_key(path):
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="ascii") as stream:
        stream.write(secrets.token_hex(_KEY_BYTES))
    return True


def main(argv: Sequence[str] | None = None) -> int:
    match list(sys.argv[1:] if argv is None else argv):
        case ["ensure"]:
            ensure_key_file()
            return 0
        case _:
            sys.stderr.write("usage: python -m teatree.django_secret_key ensure\n")
            return EX_BAD_CALL


if __name__ == "__main__":
    raise SystemExit(main())
